package service

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"regexp"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/ctxkey"
	"github.com/tidwall/gjson"
)

type geminiProbeDiagnosticScopeKey struct{}

type geminiProbeDiagnosticScope struct {
	monitorID int64
	account   *Account
	model     string
}

type geminiHealthProbeRequestedModelKey struct{}

// WithGeminiMonitorProbeDiagnostics is set by the gateway after authenticating
// a managed monitor Key. It does not create an operational cost scope.
func WithGeminiMonitorProbeDiagnostics(ctx context.Context, monitorID int64, account *Account, model string) context.Context {
	return context.WithValue(ctx, geminiProbeDiagnosticScopeKey{}, geminiProbeDiagnosticScope{
		monitorID: monitorID,
		account:   account,
		model:     model,
	})
}

// HasGeminiMonitorProbeDiagnostics reports whether the transport needs decoded usage for a managed monitor.
func HasGeminiMonitorProbeDiagnostics(ctx context.Context) bool {
	scope, ok := ctx.Value(geminiProbeDiagnosticScopeKey{}).(geminiProbeDiagnosticScope)
	return ok && scope.monitorID > 0
}

var geminiProbeIdentifier = regexp.MustCompile(`^[A-Za-z0-9._:/-]{1,128}$`)
var geminiProbeHostname = regexp.MustCompile(`^[A-Za-z0-9.:-]{1,253}$`)

func safeGeminiProbeIdentifier(value string) string {
	if geminiProbeIdentifier.MatchString(value) {
		return value
	}
	return ""
}

type geminiProbeDiagnostic struct {
	ctx           context.Context
	started       time.Time
	fields        []slog.Attr
	httpStatus    int
	requestID     string
	responseModel string
	usage         map[string]int64
}

func newGeminiProbeDiagnostic(req *http.Request, scope OperationalCostScope, protocol string) *geminiProbeDiagnostic {
	if protocol != "gemini" {
		return nil
	}
	ctx := req.Context()
	monitor, managed := ctx.Value(geminiProbeDiagnosticScopeKey{}).(geminiProbeDiagnosticScope)
	source, requestedModel, account := scope.Source, scope.Model, scope.Account
	if managed && monitor.monitorID > 0 {
		source, requestedModel, account = OperationalCostSourceChannelMonitor, monitor.model, monitor.account
	} else if source != OperationalCostSourceHealthProbe && source != OperationalCostSourceManualHealthProbe {
		return nil
	} else if originalModel, ok := ctx.Value(geminiHealthProbeRequestedModelKey{}).(string); ok {
		requestedModel = originalModel
	}

	host := req.URL.Hostname()
	if !geminiProbeHostname.MatchString(host) {
		host = ""
	}
	upstreamModel := operationalHTTPModel(req)
	requestedModel = firstNonEmpty(requestedModel, upstreamModel)
	clientRequestID, _ := ctx.Value(ctxkey.ClientRequestID).(string)
	fields := []slog.Attr{
		slog.String("source", source),
		slog.String("upstream_host", host),
		slog.Int64("request_body_bytes", req.ContentLength),
		slog.String("requested_model", safeGeminiProbeIdentifier(requestedModel)),
		slog.String("upstream_model", safeGeminiProbeIdentifier(upstreamModel)),
	}
	if account != nil {
		fields = append(fields, slog.Int64("account_id", account.ID))
		if account.UpstreamConfigID != nil {
			fields = append(fields, slog.Int64("upstream_config_id", *account.UpstreamConfigID))
		}
	}
	if managed && monitor.monitorID > 0 {
		fields = append(fields, slog.Int64("monitor_id", monitor.monitorID),
			slog.String("client_request_id", safeGeminiProbeIdentifier(clientRequestID)))
	} else {
		fields = append(fields, slog.String("round_id", safeGeminiProbeIdentifier(scope.RoundID)))
	}
	return &geminiProbeDiagnostic{ctx: ctx, started: time.Now(), fields: fields}
}

func (d *geminiProbeDiagnostic) observeResponse(resp *http.Response) {
	if resp == nil {
		return
	}
	d.httpStatus = resp.StatusCode
	d.requestID = safeGeminiProbeIdentifier(operationalUpstreamRequestID(resp.Header))
}

func (d *geminiProbeDiagnostic) observeValue(value gjson.Result) {
	for _, envelope := range []gjson.Result{value, value.Get("response"), value.Get("response.response")} {
		if model := envelope.Get("modelVersion"); model.Type == gjson.String {
			if name := safeGeminiProbeIdentifier(model.Str); name != "" {
				d.responseModel = name
			}
		}
		usage := envelope.Get("usageMetadata")
		if !usage.IsObject() {
			continue
		}
		for _, name := range []string{"promptTokenCount", "cachedContentTokenCount", "candidatesTokenCount", "thoughtsTokenCount", "toolUsePromptTokenCount", "totalTokenCount"} {
			count := usage.Get(name)
			if validOperationalCount(count) {
				if d.usage == nil {
					d.usage = make(map[string]int64)
				}
				d.usage[name] = count.Int()
			}
		}
	}
}

func (d *geminiProbeDiagnostic) log(err error) {
	fields := append(d.fields,
		slog.Int("http_status", d.httpStatus),
		slog.String("upstream_request_id", d.requestID),
		slog.String("response_model_version", d.responseModel),
		slog.Int64("duration_ms", time.Since(d.started).Milliseconds()),
	)
	if d.usage != nil {
		fields = append(fields, slog.Any("usage_metadata", d.usage))
	}
	switch {
	case errors.Is(err, context.DeadlineExceeded):
		fields = append(fields, slog.String("transport_result", "timeout"))
	case errors.Is(err, context.Canceled):
		fields = append(fields, slog.String("transport_result", "cancelled"))
	case err != nil && !errors.Is(err, io.EOF):
		fields = append(fields, slog.String("transport_result", "error"))
	}
	slog.LogAttrs(d.ctx, slog.LevelInfo, "gemini_probe_usage", fields...)
}
