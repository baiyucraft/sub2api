package service

import (
	"bytes"
	"compress/gzip"
	"context"
	"errors"
	"io"
	"math"
	"mime"
	"net/http"
	"net/http/httptrace"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/Wei-Shaw/sub2api/internal/pkg/xai"
	"github.com/google/uuid"
	"github.com/tidwall/gjson"
)

const operationalUsageBodyLimit = 512 << 10
const maxOperationalTokenCount = 1 << 40

// ObserveOperationalHTTPRequest records usage from bytes that the caller was
// already going to read. It never drains, retries, or extends an HTTP attempt.
func ObserveOperationalHTTPRequest(req *http.Request, send func(*http.Request) (*http.Response, error)) (*http.Response, error) {
	r := operationalCosts.Load()
	if req == nil || req.Context().Err() != nil {
		return send(req)
	}
	scope, ok := req.Context().Value(operationalCostScopeKey{}).(OperationalCostScope)
	if !HasGeminiMonitorProbeDiagnostics(req.Context()) && (!ok || scope.Source == "") {
		return send(req)
	}
	protocol := operationalHTTPProtocol(req, scope)
	diagnostic := newGeminiProbeDiagnostic(req, scope, protocol)
	recordCost := r != nil && ok && scope.Source != "" && protocol != ""
	if !recordCost && diagnostic == nil {
		return send(req)
	}
	capture := &operationalUsageReader{diagnostic: diagnostic}
	entry := &capture.entry
	if recordCost {
		capture.recorder = r
		requestBody := operationalHTTPRequestBody(req)
		*entry = OperationalCostEntry{Model: operationalRequestModel(req, requestBody), Protocol: protocol}
		entry.Usage.Requests = 1
		mergeOperationalCostScope(entry, scope)
		capture.price = operationalCostPricing(r.billing, entry.Model, scope.Account, entry.OccurredAt)
		capture.quotaOnly = scope.Account != nil && scope.Account.IsCodingPlan()
		switch protocol {
		case "responses", "chat_completions":
			capture.serviceTier = optionalStringValue(extractOpenAIServiceTierFromBody(requestBody))
			capture.reasoningEffort = optionalStringValue(extractOpenAIReasoningEffortFromBody(requestBody, entry.Model))
		case "anthropic":
			capture.serviceTier = optionalStringValue(anthropicSpeedServiceTier(scope.Account, gjson.GetBytes(requestBody, "speed").String(), entry.Model))
			capture.reasoningEffort = optionalStringValue(NormalizeClaudeOutputEffort(gjson.GetBytes(requestBody, "output_config.effort").String()))
		case "gemini":
			capture.reasoningEffort = optionalStringValue(extractGeminiReasoningEffortFromBody(requestBody))
			if capture.price != nil {
				capture.upstreamPriceFactor = VertexUpstreamPriceMultiplier(scope.Account, entry.Model, geminiCachedContentLocationInBody(requestBody))
			}
		}
	}
	var sent atomic.Bool
	ctx := httptrace.WithClientTrace(req.Context(), &httptrace.ClientTrace{
		WroteHeaders: func() { sent.Store(true) },
		WroteRequest: func(info httptrace.WroteRequestInfo) {
			if info.Err == nil {
				sent.Store(true)
			}
		},
	})
	resp, err := send(req.WithContext(ctx))
	if diagnostic != nil {
		diagnostic.observeResponse(resp)
	}
	if resp != nil {
		entry.HTTPStatus = resp.StatusCode
		if id := operationalUpstreamRequestID(resp.Header); id != "" && len(id) <= 128 {
			entry.RequestID = id
		}
		if scope.Source == OperationalCostSourceLive && resp.StatusCode >= 200 && resp.StatusCode < 300 {
			if id, parseErr := liveCallIDFromLocation(resp.Header.Get("Location")); parseErr == nil {
				entry.RequestID = hashLiveCallID(id)
			}
		}
	}
	if scope.Source == OperationalCostSourceChannelMonitor && (scope.LocalMonitor || !scope.VerifiedExternalMonitor) {
		entry.Status, entry.Reason = "unknown", "monitor_attribution_unverified"
		if scope.LocalMonitor && resp != nil {
			if id, parseErr := uuid.Parse(resp.Header.Get("X-Client-Request-ID")); parseErr == nil && id != uuid.Nil {
				entry.RequestID = "client:" + id.String()
				entry.Reason = "local_gateway_usage_pending"
			}
		}
	}
	if resp == nil || resp.Body == nil || err != nil {
		if sent.Load() || resp != nil {
			capture.finish(err)
		} else if diagnostic != nil {
			diagnostic.log(err)
		}
		return resp, err
	}
	contentType, _, _ := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if contentType != "" && contentType != "text/event-stream" && contentType != "application/json" &&
		!strings.HasSuffix(contentType, "+json") && contentType != "text/plain" && contentType != "application/octet-stream" {
		capture.finish(nil)
		return resp, err
	}
	capture.ReadCloser = resp.Body
	capture.streaming = contentType == "text/event-stream"
	resp.Body = capture
	return resp, err
}

func operationalUpstreamRequestID(header http.Header) string {
	return strings.TrimSpace(firstNonEmpty(header.Get("X-Request-ID"), header.Get("Request-ID"), header.Get("Xai-Request-ID")))
}

func operationalHTTPProtocol(req *http.Request, scope OperationalCostScope) string {
	if req.URL == nil {
		return ""
	}
	path := strings.ToLower(strings.TrimRight(req.URL.Path, "/"))
	if (scope.Source == OperationalCostSourceExternalSearch || scope.Source == OperationalCostSourceExternalSearchTest) &&
		scope.Protocol == "search" && strings.HasSuffix(path, "/search") &&
		(req.Method == http.MethodPost || req.Method == http.MethodGet) {
		return scope.Protocol
	}
	if req.Method != http.MethodPost {
		return ""
	}
	switch {
	case scope.Source == OperationalCostSourceLive && scope.Protocol == "codex_live" && strings.HasSuffix(path, "/realtime/calls"):
		return scope.Protocol
	case strings.HasSuffix(path, "/chat/completions"):
		return "chat_completions"
	case strings.HasSuffix(path, "/responses"), strings.HasSuffix(path, "/responses/compact"):
		return "responses"
	case strings.HasSuffix(path, "/messages"):
		return "anthropic"
	case strings.HasSuffix(path, ":streamgeneratecontent"), strings.HasSuffix(path, ":generatecontent"):
		return "gemini"
	case strings.HasSuffix(path, "/images/generations"), strings.HasSuffix(path, "/images/edits"):
		return "images"
	case strings.HasSuffix(path, "/videos/generations"), strings.HasSuffix(path, "/videos"):
		return "video"
	case strings.HasSuffix(path, "/tts"), strings.HasSuffix(path, "/stt"), strings.HasSuffix(path, "/audio/speech"),
		strings.HasSuffix(path, "/audio/transcriptions"), strings.HasSuffix(path, "/custom-voices"):
		return "audio"
	case strings.HasSuffix(path, "/moderations"):
		return "moderations"
	case strings.HasSuffix(path, "/systemone"):
		return "typesafe_systemone"
	default:
		return ""
	}
}

func operationalHTTPModel(req *http.Request) string {
	return operationalRequestModel(req, operationalHTTPRequestBody(req))
}

func operationalRequestModel(req *http.Request, body []byte) string {
	if req.URL != nil {
		if _, after, ok := strings.Cut(req.URL.Path, "/models/"); ok {
			if model, _, ok := strings.Cut(after, ":"); ok {
				return model
			}
		}
	}
	return firstNonEmpty(gjson.GetBytes(body, "model").String(), gjson.GetBytes(body, "request.model").String())
}

func operationalHTTPRequestBody(req *http.Request) []byte {
	if req.GetBody == nil || req.ContentLength > 128<<10 {
		return nil
	}
	body, err := req.GetBody()
	if err != nil {
		return nil
	}
	defer body.Close()
	// Antigravity streams send a gzip envelope. Observe only the cloned body
	// and enforce the same budget on decompressed data.
	var reader io.Reader = body
	if strings.EqualFold(req.Header.Get("Content-Encoding"), "gzip") {
		zr, err := gzip.NewReader(io.LimitReader(body, 128<<10))
		if err != nil {
			return nil
		}
		defer zr.Close()
		reader = zr
	}
	data, err := io.ReadAll(io.LimitReader(reader, (128<<10)+1))
	if err != nil || len(data) > 128<<10 {
		return nil
	}
	return data
}

type operationalUsageReader struct {
	io.ReadCloser
	recorder            *operationalCostRecorder
	entry               OperationalCostEntry
	price               *ResolvedPricing
	quotaOnly           bool
	mu                  sync.Mutex
	once                sync.Once
	body                []byte
	streaming           bool
	droppedLine         bool
	droppedBody         bool
	frameParser         openAICompatSSEFrameParser
	frameBytes          int
	droppedFrame        bool
	finished            bool
	inputSeen           bool
	chatFinished        bool
	openAITotalTokens   int
	serviceTier         string
	reasoningEffort     string
	upstreamPriceFactor float64
	diagnostic          *geminiProbeDiagnostic
}

func (r *operationalUsageReader) Read(p []byte) (int, error) {
	n, err := r.ReadCloser.Read(p)
	if n != 0 {
		r.mu.Lock()
		if !r.finished {
			r.capture(p[:n])
		}
		r.mu.Unlock()
	}
	if err != nil {
		r.finish(err)
	}
	return n, err
}

func (r *operationalUsageReader) Close() error {
	err := r.ReadCloser.Close()
	r.finish(err)
	return err
}

func (r *operationalUsageReader) capture(data []byte) {
	if r.droppedBody {
		return
	}
	if !r.streaming && len(r.body)+len(data) <= operationalUsageBodyLimit {
		r.body = append(r.body, data...)
		head := bytes.TrimSpace(r.body)
		if bytes.HasPrefix(head, []byte("data:")) || bytes.HasPrefix(head, []byte("event:")) || bytes.HasPrefix(head, []byte(":")) {
			r.streaming = true
			data, r.body = r.body, nil
		} else {
			return
		}
	}
	if !r.streaming {
		r.body = nil
		r.droppedBody = true
		return
	}
	for len(data) != 0 {
		line, rest, complete := bytes.Cut(data, []byte("\n"))
		if !r.droppedLine && len(r.body)+len(line) <= operationalUsageBodyLimit {
			r.body = append(r.body, line...)
		} else {
			r.droppedLine = true
		}
		if !complete {
			return
		}
		r.captureLine()
		r.body = r.body[:0]
		r.droppedLine = false
		data = rest
	}
}

func (r *operationalUsageReader) captureLine() {
	if r.droppedLine || len(r.body)+1+r.frameBytes > operationalUsageBodyLimit {
		r.frameParser = openAICompatSSEFrameParser{}
		r.droppedFrame = true
	}
	line := bytes.TrimSuffix(r.body, []byte("\r"))
	if len(line) == 0 && !r.droppedLine {
		if !r.droppedFrame {
			r.captureSSEFrame(r.frameParser.Finish())
		}
		r.frameBytes = 0
		r.droppedFrame = false
		return
	}
	if !r.droppedFrame {
		r.frameBytes += len(r.body) + 1
		r.captureSSEFrame(r.frameParser.AddLine(string(line)))
	}
}

func (r *operationalUsageReader) captureSSEFrame(frame openAICompatSSEFrame, ok bool) {
	if ok {
		forEachOpenAISSEFramePayload(frame, func(eventType string, data []byte) {
			r.captureJSONEvent(data, eventType)
		})
	}
}

func (r *operationalUsageReader) captureJSON(data []byte) {
	r.captureJSONEvent(data, "")
}

func (r *operationalUsageReader) captureJSONEvent(data []byte, eventType string) {
	if !gjson.ValidBytes(data) {
		return
	}
	value := gjson.ParseBytes(data)
	if value.IsArray() {
		value.ForEach(func(_ gjson.Result, chunk gjson.Result) bool {
			r.captureValue(chunk, eventType)
			return true
		})
		return
	}
	r.captureValue(value, eventType)
}

func (r *operationalUsageReader) captureValue(value gjson.Result, eventType string) {
	if r.diagnostic != nil {
		r.diagnostic.observeValue(value)
	}
	protocol := r.entry.Protocol
	usage := r.entry.Usage
	var complete bool
	switch protocol {
	case "responses", "chat_completions", "images", "moderations", "typesafe_systemone":
		response := value.Get("response")
		if !response.Exists() {
			response = value
		}
		var u gjson.Result
		for _, path := range openAIUsageEnvelopePaths {
			if candidate := value.Get(path.usagePath); candidate.IsObject() {
				u = candidate
				break
			}
		}
		inputPresent := operationalHasCount(u, "input_tokens", "prompt_tokens")
		outputPresent := operationalHasCount(u, "output_tokens", "completion_tokens")
		r.inputSeen = r.inputSeen || inputPresent
		final := r.isFinalOpenAIUsage(value, eventType)
		if usage.Complete && !final {
			return
		}
		updateOperationalToken(&usage.Tokens.InputTokens, u, "input_tokens", "prompt_tokens")
		updateOperationalToken(&usage.Tokens.OutputTokens, u, "output_tokens", "completion_tokens")
		if outputPresent {
			r.openAITotalTokens = 0 // An updated output count needs a corresponding total.
		}
		updateOperationalToken(&r.openAITotalTokens, u, "total_tokens")
		updateOperationalToken(&usage.Tokens.CacheReadTokens, u,
			"input_tokens_details.cached_tokens", "prompt_tokens_details.cached_tokens",
			"cache_read_input_tokens", "cache_read_tokens", "cached_tokens", "prompt_cache_hit_tokens")
		const cacheWriteDetails = "cache_write_tokens_details"
		cacheWritePaths := []string{"input_tokens_details.cache_write_tokens", "prompt_tokens_details.cache_write_tokens",
			"input_tokens_details.cache_creation_tokens", "prompt_tokens_details.cache_creation_tokens",
			"cache_write_tokens", "cache_creation_input_tokens", "cache_write_input_tokens", "cache_creation_tokens"}
		if operationalHasCount(u, cacheWritePaths...) || u.Get("input_tokens_details."+cacheWriteDetails).Exists() || u.Get("prompt_tokens_details."+cacheWriteDetails).Exists() {
			updateOperationalToken(&usage.Tokens.CacheCreationTokens, u, cacheWritePaths...)
			usage.Tokens.CacheCreation30mTokens, usage.Tokens.CacheCreation12hTokens = openAICacheCreationTTLTokensFromUsage(u, usage.Tokens.CacheCreationTokens)
		}
		updateOperationalToken(&usage.Tokens.ImageInputTokens, u, "input_tokens_details.image_tokens", "prompt_tokens_details.image_tokens")
		updateOperationalToken(&usage.Tokens.ImageCacheReadTokens, u,
			"input_tokens_details.cached_tokens_details.image_tokens", "prompt_tokens_details.cached_tokens_details.image_tokens")
		updateOperationalToken(&usage.Tokens.ImageOutputTokens, u, "output_tokens_details.image_tokens", "completion_tokens_details.image_tokens")
		updateOperationalToken(&usage.ReasoningTokens, u, "completion_tokens_details.reasoning_tokens", "output_tokens_details.reasoning_tokens")
		// Progressive input can support a final output count. Untyped legacy
		// snapshots must carry both counts together.
		complete = outputPresent && ((final && r.inputSeen) || (inputPresent && r.isLegacyOpenAIUsage(value, eventType)))
		r.serviceTier = firstNonEmpty(response.Get("service_tier").String(), r.serviceTier)
		if r.entry.Source == OperationalCostSourceExternalModeration && response.Get("model").Type == gjson.String {
			r.entry.Model = firstNonEmpty(response.Get("model").String(), r.entry.Model)
		}
	case "anthropic":
		u := value.Get("usage")
		if message := value.Get("message.usage"); message.Exists() {
			u = message
		}
		updateOperationalToken(&usage.Tokens.InputTokens, u, "input_tokens")
		updateOperationalToken(&usage.Tokens.OutputTokens, u, "output_tokens")
		updateOperationalToken(&usage.Tokens.CacheCreationTokens, u, "cache_creation_input_tokens")
		updateOperationalToken(&usage.Tokens.CacheReadTokens, u, "cache_read_input_tokens")
		updateOperationalToken(&usage.Tokens.CacheCreation5mTokens, u, "cache_creation.ephemeral_5m_input_tokens")
		updateOperationalToken(&usage.Tokens.CacheCreation1hTokens, u, "cache_creation.ephemeral_1h_input_tokens")
		// Streaming Messages splits input/cache on message_start and final
		// output on message_delta. Neither message_start alone nor a stop
		// event without usage proves all chargeable usage.
		evt := value.Get("type").String()
		if operationalHasCount(u, "input_tokens") {
			r.inputSeen = true
		}
		complete = r.inputSeen && operationalHasCount(u, "output_tokens") && (evt == "message_delta" || evt == "message" || !r.streaming)
	case "gemini":
		u := value.Get("usageMetadata")
		if !u.Exists() {
			u = value.Get("response.usageMetadata")
		}
		if !u.Exists() {
			return
		}
		updateOperationalToken(&usage.Tokens.InputTokens, u, "promptTokenCount")
		updateOperationalToken(&usage.Tokens.CacheReadTokens, u, "cachedContentTokenCount")
		updateOperationalToken(&usage.Tokens.OutputTokens, u, "candidatesTokenCount")
		updateOperationalToken(&usage.ReasoningTokens, u, "thoughtsTokenCount")
		for _, detail := range u.Get("candidatesTokensDetails").Array() {
			if detail.Get("modality").String() == "IMAGE" {
				updateOperationalToken(&usage.Tokens.ImageOutputTokens, detail, "tokenCount")
				break
			}
		}
		if geminiOperationalUsageComplete(u) && !operationalHasCount(u, "candidatesTokenCount") {
			usage.Tokens.OutputTokens = max(0, int(u.Get("totalTokenCount").Int())-usage.Tokens.InputTokens-usage.ReasoningTokens)
		}
		complete = geminiOperationalUsageComplete(u)
	case "search":
		switch r.entry.Provider {
		case "tavily":
			if credits := value.Get("usage.credits"); credits.Type == gjson.Number && credits.Num >= 0 && !math.IsInf(credits.Num, 0) {
				usage.Units, usage.Unit = credits.Num, "credits"
				complete = true
			}
		case "exa":
			if cost := value.Get("costDollars.total"); cost.Type == gjson.Number && validOperationalAmount(cost.Num) {
				r.entry.BaseCost, r.entry.Currency = &cost.Num, "USD"
				complete = true
			}
		}
	}
	usage.Complete = usage.Complete || complete
	r.entry.Usage = usage
}

func operationalHasCount(value gjson.Result, paths ...string) bool {
	for _, path := range paths {
		if validOperationalCount(value.Get(path)) {
			return true
		}
	}
	return false
}

func geminiOperationalUsageComplete(usage gjson.Result) bool {
	return operationalHasCount(usage, "promptTokenCount") && operationalHasCount(usage, "totalTokenCount", "candidatesTokenCount")
}

func (r *operationalUsageReader) isFinalOpenAIUsage(value gjson.Result, eventType string) bool {
	if !r.streaming {
		return true
	}
	switch r.entry.Protocol {
	case "responses":
		return openAIStreamEventTypeIsTerminal(eventType)
	case "chat_completions":
		choices := operationalChatChoices(value)
		for _, choice := range choices.Array() {
			if reason := choice.Get("finish_reason"); reason.Type == gjson.String && strings.TrimSpace(reason.Str) != "" {
				r.chatFinished = true
				break
			}
		}
		return r.chatFinished || (choices.IsArray() && len(choices.Array()) == 0)
	default:
		return true
	}
}

func (r *operationalUsageReader) isLegacyOpenAIUsage(value gjson.Result, eventType string) bool {
	switch r.entry.Protocol {
	case "responses":
		return eventType == ""
	case "chat_completions":
		return !operationalChatChoices(value).Exists()
	default:
		return false
	}
}

func operationalChatChoices(value gjson.Result) gjson.Result {
	if choices := value.Get("choices"); choices.Exists() {
		return choices
	}
	return value.Get("data.choices")
}

func updateOperationalToken(target *int, value gjson.Result, paths ...string) {
	for _, path := range paths {
		count := value.Get(path)
		if validOperationalCount(count) {
			*target = int(count.Int())
			return
		}
	}
}

func validOperationalCount(count gjson.Result) bool {
	return count.Type == gjson.Number && count.Num >= 0 && count.Num <= maxOperationalTokenCount && math.Trunc(count.Num) == count.Num
}

func (r *operationalUsageReader) billingUsage() OperationalCostUsage {
	usage := r.entry.Usage
	tokens := &usage.Tokens
	switch r.entry.Protocol {
	case "chat_completions", "responses", "images":
		if r.inputSeen {
			tokens.OutputTokens = int(xai.IncludeIndependentReasoningTokens(int64(tokens.InputTokens), int64(tokens.OutputTokens), int64(r.openAITotalTokens), int64(usage.ReasoningTokens)))
		}
		tokens.ImageCacheReadTokens = min(tokens.ImageCacheReadTokens, tokens.ImageInputTokens, tokens.CacheReadTokens)
		tokens.ImageInputTokens -= tokens.ImageCacheReadTokens
		tokens.InputTokens = max(0, tokens.InputTokens-tokens.CacheReadTokens-tokens.CacheCreationTokens)
	case "gemini":
		tokens.InputTokens = max(0, tokens.InputTokens-tokens.CacheReadTokens)
		tokens.OutputTokens += usage.ReasoningTokens
	}
	return usage
}

func (r *operationalUsageReader) finish(err error) {
	r.once.Do(func() {
		r.mu.Lock()
		defer r.mu.Unlock()
		r.finished = true
		if r.streaming {
			if r.droppedLine || len(r.body) != 0 {
				r.captureLine()
			}
			if !r.droppedFrame {
				r.captureSSEFrame(r.frameParser.Finish())
			}
		} else {
			r.captureJSON(bytes.TrimSpace(r.body))
		}
		r.body = nil
		if r.diagnostic != nil {
			r.diagnostic.log(err)
		}
		if r.recorder == nil {
			return
		}
		r.entry.Usage = r.billingUsage()
		if r.entry.Status == "" && err != nil && !errors.Is(err, io.EOF) {
			r.entry.Reason = "response_interrupted"
			if errors.Is(err, context.DeadlineExceeded) {
				r.entry.Reason = "response_timeout"
			}
		}
		priceOperationalCost(r.recorder, &r.entry, r.price, r.serviceTier, r.reasoningEffort, r.quotaOnly, r.upstreamPriceFactor)
		r.recorder.submit(r.entry)
	})
}
