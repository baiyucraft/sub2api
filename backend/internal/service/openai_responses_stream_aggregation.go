package service

import (
	"bytes"
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/tidwall/gjson"
)

var errForcedResponsesStreamIdle = errors.New("upstream Responses stream idle timeout")

func (s *OpenAIGatewayService) handleForcedResponsesStream(ctx context.Context, resp *http.Response, c *gin.Context, account *Account, originalModel, mappedModel string, passthrough bool) (*openaiNonStreamingResult, error) {
	headers := resp.Header.Clone()
	if headers == nil {
		headers = make(http.Header)
	}
	headers.Del("Content-Length")
	headers.Del("Content-Encoding")
	headers.Del("Transfer-Encoding")
	headers.Set("Content-Type", "application/json; charset=utf-8")
	jsonResponse := *resp
	jsonResponse.Header = headers

	maxBytes := resolveUpstreamResponseReadLimit(s.cfg)
	if resp.Body != nil {
		resp.Body = s.wrapForcedResponsesUpstreamBody(resp.Body, maxBytes)
		if mapping, ok := openAIResponsesClientToolMapping(c); !passthrough && ok && isEventStreamResponse(resp.Header) {
			maxLineSize := defaultMaxLineSize
			if s.cfg != nil && s.cfg.Gateway.MaxLineSize > 0 {
				maxLineSize = s.cfg.Gateway.MaxLineSize
			}
			resp.Body = newResponsesClientToolStreamBody(resp.Body, mapping, maxLineSize, s.cfg)
		}
	}
	stream, readErr := s.readForcedResponsesStream(resp.Body, maxBytes)
	body := stream.body
	message := "Upstream Responses stream ended without a valid terminal response"
	observer := upstreamResponseModelObserverFromContext(c)
	if observer == nil {
		observer = beginUpstreamResponseModelObservation(c)
	}
	if bodyHasSSEFraming(body) {
		observeOpenAISSEBody(observer, string(body))
	} else if errors.Is(readErr, io.EOF) && isForcedResponsesObject(body) {
		usage, usageOK := extractOpenAIUsageFromJSONBytes(body)
		if forcedResponsesObjectIsTerminal(body) {
			jsonResponse.Body = io.NopCloser(bytes.NewReader(body))
			if passthrough {
				return s.handleNonStreamingResponsePassthrough(ctx, &jsonResponse, c, account, originalModel, mappedModel)
			}
			if usageOK {
				return s.handleNonStreamingResponse(ctx, &jsonResponse, c, account, originalModel, mappedModel)
			}
		}
		observer.ObserveOpenAI(body, strings.TrimSpace(gjson.GetBytes(body, "type").String()))
		message = "Upstream returned an invalid non-streaming Responses response"
		if usageOK {
			stream.usage = usage
		}
		stream.terminalPayload = body
	}

	if stream.terminalType == "response.failed" || stream.terminalType == "error" {
		message := firstNonEmpty(extractOpenAISSEErrorMessage(stream.terminalPayload), "Upstream Responses stream failed")
		partial := stream.partialResult(c)
		failover := s.nonStreamingTerminalFailureFailover(c, resp, account, passthrough, stream.terminalType, stream.terminalPayload, message, mappedModel)
		if partial == nil && failover != nil {
			return nil, failover
		}
		return partial, s.writeOpenAINonStreamingProtocolError(&jsonResponse, c, account, stream.terminalPayload, message)
	}

	if stream.terminalType != "" {
		var result *openaiNonStreamingResult
		var err error
		if passthrough {
			result, err = s.handlePassthroughSSEToJSON(&jsonResponse, c, account, body, originalModel, mappedModel)
		} else {
			result, err = s.handleSSEToJSON(&jsonResponse, c, account, body, originalModel, mappedModel)
		}
		if err == nil {
			// The SSE usage parser retains progress when the terminal event
			// reports zero tokens and marks cache evidence with completion.
			*result.usage = stream.usage
			return result, nil
		}
		return stream.partialResult(c),
			s.writeOpenAINonStreamingProtocolError(&jsonResponse, c, account, stream.terminalPayload, "Unable to assemble upstream Responses JSON")
	}

	switch {
	case errors.Is(readErr, ErrUpstreamResponseBodyTooLarge):
		message = "Upstream response too large"
	case errors.Is(readErr, errForcedResponsesStreamIdle):
		message = "Upstream Responses stream idle timeout"
	}
	return stream.partialResult(c), s.writeOpenAINonStreamingProtocolError(&jsonResponse, c, account, stream.terminalPayload, message)
}

type forcedResponsesStream struct {
	body            []byte
	terminalType    string
	terminalPayload []byte
	usage           OpenAIUsage
}

func (stream *forcedResponsesStream) partialResult(c *gin.Context) *openaiNonStreamingResult {
	bodyText := string(stream.body)
	usage := &stream.usage
	imageCount := countOpenAIImageOutputsFromSSEBody(bodyText)
	imageSizes := collectOpenAIImageOutputSizesFromSSEBody(bodyText)
	if imageCount == 0 && len(stream.terminalPayload) > 0 {
		imageCount = countOpenAIResponseImageOutputsFromJSONBytes(stream.terminalPayload)
		imageSizes = collectOpenAIResponseImageOutputSizesFromJSONBytes(stream.terminalPayload)
	}
	if !openAIUsageHasTokens(usage) && imageCount == 0 {
		return nil
	}
	usage.CacheUsageEvidence = cacheUsageWithStreamCompletion(usage.CacheUsageEvidence, false)
	return &openaiNonStreamingResult{
		upstreamIncomplete: true,
		clientDisconnect:   c.Request.Context().Err() != nil,
		OpenAIUsage:        usage,
		usage:              usage,
		responseID:         extractOpenAIResponseIDFromJSONBytes(stream.terminalPayload),
		imageCount:         imageCount,
		imageOutputSizes:   imageSizes,
	}
}

func (s *OpenAIGatewayService) readForcedResponsesStream(body io.Reader, maxBytes int64) (forcedResponsesStream, error) {
	var stream forcedResponsesStream
	if body == nil {
		return stream, io.EOF
	}
	limited := &io.LimitedReader{R: body, N: maxBytes + 1}
	lines := newBoundedSSELineReader(limited, s.cfg)
	var aggregate bytes.Buffer
	var parser openAICompatSSEFrameParser
	var frameStart int
	var bytesRead int64
	for {
		line, err := lines.ReadLine()
		bytesRead += int64(len(line))
		if bytesRead > maxBytes || (err != nil && limited.N == 0) {
			stream.body = aggregate.Bytes()[:frameStart]
			return stream, ErrUpstreamResponseBodyTooLarge
		}
		if err != nil && !errors.Is(err, io.EOF) {
			stream.body = aggregate.Bytes()[:frameStart]
			return stream, err
		}
		aggregate.Write(line)
		frame, ready := parser.AddLine(strings.TrimRight(string(line), "\r\n"))
		if errors.Is(err, io.EOF) && !ready {
			frame, ready = parser.Finish()
		}
		if ready {
			malformed := s.readForcedResponsesFrame(frame, &stream)
			if malformed {
				aggregate.Truncate(frameStart)
				if stream.terminalType != "" {
					aggregate.WriteString("event: " + stream.terminalType + "\n")
					aggregate.WriteString("data: ")
					aggregate.Write(bytes.ReplaceAll(stream.terminalPayload, []byte("\n"), []byte("\ndata: ")))
					aggregate.WriteString("\n\n")
				}
			}
			if stream.terminalType != "" || strings.TrimSpace(frame.Data) == "[DONE]" {
				stream.body = aggregate.Bytes()
				return stream, err
			}
			frameStart = aggregate.Len()
		} else if len(bytes.TrimRight(line, "\r\n")) == 0 {
			frameStart = aggregate.Len()
		}
		if err != nil {
			stream.body = aggregate.Bytes()
			return stream, err
		}
	}
}

func (s *OpenAIGatewayService) readForcedResponsesFrame(frame openAICompatSSEFrame, stream *forcedResponsesStream) (malformed bool) {
	forEachOpenAISSEFramePayload(frame, func(kind string, data []byte) {
		if stream.terminalType != "" {
			// Compatibility streams sometimes put multiple documents in one
			// frame. Only the first usable terminal can complete this attempt.
			malformed = true
			return
		}
		s.parseSSEUsageBytesWithType(data, kind, &stream.usage)
		if !openAIStreamEventTypeIsTerminal(kind) {
			return
		}
		if !gjson.ValidBytes(data) || !gjson.ParseBytes(data).IsObject() {
			malformed = true
			return
		}
		if kind != "error" && kind != "response.failed" {
			response := []byte(gjson.GetBytes(data, "response").Raw)
			if !isForcedResponsesObject(response) || !forcedResponsesObjectIsTerminal(response) {
				malformed = true
				return
			}
		}
		stream.terminalType, stream.terminalPayload = kind, data
	})
	return malformed
}

func isForcedResponsesObject(body []byte) bool {
	if !gjson.ValidBytes(body) {
		return false
	}
	id := gjson.GetBytes(body, "id")
	return id.Type == gjson.String && strings.TrimSpace(id.String()) != "" &&
		(gjson.GetBytes(body, "object").String() == "response" || gjson.GetBytes(body, "output").IsArray())
}

func forcedResponsesObjectIsTerminal(body []byte) bool {
	status := gjson.GetBytes(body, "status")
	if !status.Exists() {
		return true
	}
	switch strings.TrimSpace(status.String()) {
	case "completed", "incomplete", "cancelled", "canceled":
		return true
	default:
		return false
	}
}

// Apply transport limits before restoring tools, since that step can consume
// upstream events without emitting any bytes to the buffered response.
type forcedResponsesUpstreamBody struct {
	body      io.ReadCloser
	remaining int64
	interval  time.Duration
	closeOnce sync.Once
	closeErr  error
}

func (s *OpenAIGatewayService) wrapForcedResponsesUpstreamBody(body io.ReadCloser, maxBytes int64) io.ReadCloser {
	var interval time.Duration
	if s.cfg != nil && s.cfg.Gateway.StreamDataIntervalTimeout > 0 {
		interval = time.Duration(s.cfg.Gateway.StreamDataIntervalTimeout) * time.Second
	}
	return &forcedResponsesUpstreamBody{body: body, remaining: maxBytes, interval: interval}
}

func (r *forcedResponsesUpstreamBody) Read(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	if r.remaining == 0 {
		var extra [1]byte
		n, err := r.readWithIdle(extra[:])
		if n > 0 {
			return 0, ErrUpstreamResponseBodyTooLarge
		}
		return 0, err
	}
	if int64(len(p)) > r.remaining {
		p = p[:r.remaining]
	}
	n, err := r.readWithIdle(p)
	r.remaining -= int64(n)
	return n, err
}

func (r *forcedResponsesUpstreamBody) readWithIdle(p []byte) (int, error) {
	if r.interval <= 0 {
		return r.body.Read(p)
	}
	timedOut := make(chan struct{})
	timer := time.AfterFunc(r.interval, func() {
		_ = r.Close()
		close(timedOut)
	})
	n, err := r.body.Read(p)
	if timer.Stop() {
		return n, err
	}
	<-timedOut
	return n, errForcedResponsesStreamIdle
}

func (r *forcedResponsesUpstreamBody) Close() error {
	r.closeOnce.Do(func() { r.closeErr = r.body.Close() })
	return r.closeErr
}
