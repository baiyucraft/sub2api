package service

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"github.com/tidwall/gjson"
)

type adaptiveRequestKey struct{}
type adaptiveRequest struct {
	cfg        AdaptiveSchedulingSettings
	settings   *SettingService
	capacity   *ConcurrencyService
	health     *AdaptiveHealth
	legacyPool bool
	mu         sync.Mutex
	// Gate send boundaries separately from transport callback state. Only a
	// real account switch finalizes the preceding account's physical retries.
	boundary          sync.Mutex
	current, reserved *adaptiveAttempt
	closed            bool
}

type adaptiveAttempt struct {
	stopRenew          context.CancelFunc
	a                  *Account
	id                 AdaptiveID
	token              string
	status             int
	sent               bool
	outcome            string
	target             ConcurrencyTarget
	generation         int64
	admittedGeneration int64
}

func (s *ConcurrencyService) adaptiveHealthStore() *AdaptiveHealth {
	if s != nil {
		if provider, ok := s.cache.(interface{ AdaptiveHealthStore() *AdaptiveHealth }); ok {
			return provider.AdaptiveHealthStore()
		}
	}
	return nil
}
func adaptiveFrom(ctx context.Context) *adaptiveRequest {
	if ctx == nil {
		return nil
	}
	r, _ := ctx.Value(adaptiveRequestKey{}).(*adaptiveRequest)
	return r
}

func (s *OpenAIGatewayService) AdaptiveTextRequest(ctx context.Context) (context.Context, func()) {
	if s == nil {
		return ctx, func() {}
	}
	return newAdaptiveRequest(ctx, s.settingService, s.concurrencyService)
}
func (s *GatewayService) AdaptiveTextRequest(ctx context.Context) (context.Context, func()) {
	if s == nil {
		return ctx, func() {}
	}
	return newAdaptiveRequest(ctx, s.settingService, s.concurrencyService)
}
func (s *OpenAIGatewayService) AdaptiveLiveContext(ctx context.Context) context.Context {
	if s == nil || s.settingService == nil {
		return ctx
	}
	cfg := s.settingService.AdaptiveSettings(ctx)
	return WithAdaptiveConcurrency(ctx, cfg.Enabled && cfg.AdaptiveConcurrency)
}
func newAdaptiveRequest(ctx context.Context, settings *SettingService, capacity *ConcurrencyService) (context.Context, func()) {
	if settings == nil || adaptiveFrom(ctx) != nil {
		return ctx, func() {}
	}
	cfg := settings.AdaptiveSettings(ctx)
	if !cfg.Enabled {
		return ctx, func() {}
	}
	r := &adaptiveRequest{cfg: cfg, settings: settings, capacity: capacity, health: capacity.adaptiveHealthStore()}
	r.legacyPool = settings.hasExplicitPoolBreaker(ctx)
	ctx = WithAdaptiveConcurrency(context.WithValue(ctx, adaptiveRequestKey{}, r), cfg.AdaptiveConcurrency)
	return ctx, func() { r.flush(ctx, true) }
}

func (r *adaptiveRequest) policy(a *Account) AdaptiveSchedulingSettings {
	cfg := r.cfg
	if r.legacyPool && isOpenAIAPIKeyHealthBreakerAccount(a) {
		cfg.AccountBreaker = false
	}
	return cfg
}

// The account and key ids alone say nothing about shared capacity. Keep the
// endpoint path (some providers serve multiple deployments on a single host).
// Never pass credentials, query strings, or the request body to Redis.
func adaptiveIdentity(a *Account, model string) AdaptiveID {
	if a == nil {
		return AdaptiveID{}
	}
	id := AdaptiveID{AccountID: a.ID, Platform: a.Platform}
	model = strings.TrimSpace(model)
	if !a.IsUpstreamBound() || *a.UpstreamConfigID <= 0 || *a.UpstreamKeyID <= 0 || model == "" {
		return id
	}
	base := upstreamModelRegistryBaseURL(a)
	if a.Platform == PlatformAnthropic {
		base = getAnthropicGatewayBaseURL(a)
	}
	u, err := url.Parse(strings.TrimSpace(base))
	if err != nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") {
		return id
	}
	address := u.Scheme + "://" + strings.ToLower(u.Host) + strings.TrimRight(u.EscapedPath(), "/")
	id.Route = adaptiveDigest(fmt.Sprintf("%d\x00%s\x00%s\x00%s", *a.UpstreamConfigID, address, a.Platform, model))
	// The same physical credential may be present under multiple account rows.
	if key := strings.TrimSpace(a.GetCredential("api_key")); key != "" {
		id.Key = adaptiveDigest(key)
	} else {
		id.Key = fmt.Sprint(*a.UpstreamKeyID)
	}
	return id
}

func (r *adaptiveRequest) register(ctx context.Context, a *Account, model string) {
	if r == nil || a == nil {
		return
	}
	id := adaptiveIdentity(a, model).withPolicy(r.policy(a))
	// Keep physical admission separate from the last valid receipt. A later
	// Key can enter the same pool before the former stream's callback runs.
	generation := adaptiveAdmissionGeneration(ctx, a.SchedulingConcurrencyTarget())
	r.boundary.Lock()
	defer r.boundary.Unlock()
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return
	}
	previous, p := r.current, r.reserved
	r.reserved = nil
	if previous != nil && previous.id == id {
		if !previous.sent {
			previous.admittedGeneration = generation
		}
		r.mu.Unlock()
		r.settle(ctx, p)
		return
	}
	r.current = nil
	r.mu.Unlock()
	if previous != nil && previous.a.ID == a.ID {
		// A remapped retry cannot settle a probe for the former model.
		previous.outcome = ""
	}
	r.settle(ctx, previous)
	if p != nil && p.id != id {
		r.settle(ctx, p)
		p = nil
	}
	if p == nil {
		p = &adaptiveAttempt{a: a, id: id}
	}
	r.mu.Lock()
	p.admittedGeneration = generation
	r.current = p
	r.mu.Unlock()
	if p.token != "" {
		return
	}
	if r.health != nil && (r.policy(a).AccountBreaker || r.cfg.RouteHealth && id.Route != "") {
		readCtx, cancel := context.WithTimeout(ctx, 80*time.Millisecond)
		defer cancel()
		state := r.health.Read(readCtx, []AdaptiveID{id})[a.ID]
		if (state.RouteState == "half_open" && r.cfg.RouteHealth || state.AccountState == "half_open" && r.policy(a).AccountBreaker) && !state.Probe {
			p.token = r.health.Claim(readCtx, id)
			r.renew(ctx, p)
		}
	}
}

// Each claimed recovery probe owns exactly one renewable lease until
// completion. The request lifetime also bounds renewals on client abort.
func (r *adaptiveRequest) renew(parent context.Context, p *adaptiveAttempt) {
	if p.token == "" {
		return
	}
	ctx, stop := context.WithCancel(parent)
	p.stopRenew = stop
	go func(id AdaptiveID, token string) {
		ticker := time.NewTicker(10 * time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				op, cancel := context.WithTimeout(ctx, time.Second)
				ok := r.health.Renew(op, id, token)
				cancel()
				if !ok {
					return
				}
			}
		}
	}(p.id, p.token)
}

func (r *adaptiveRequest) reserve(ctx context.Context, a *Account, id AdaptiveID) bool {
	id = id.withPolicy(r.policy(a))
	r.boundary.Lock()
	defer r.boundary.Unlock()
	if r.closed {
		return false
	}
	if p := r.current; p != nil && p.id == id {
		return p.token != ""
	}
	if p := r.reserved; p != nil {
		if p.id == id {
			return p.token != ""
		}
		r.reserved = nil
		r.settle(ctx, p)
	}
	bounded, cancel := context.WithTimeout(ctx, 80*time.Millisecond)
	defer cancel()
	token := r.health.Claim(bounded, id)
	if token == "" {
		return false
	}
	p := &adaptiveAttempt{a: a, id: id, token: token}
	r.renew(ctx, p)
	r.reserved = p
	return true
}

func markAdaptiveWSWritten(ctx context.Context, accountID int64) {
	r := adaptiveFrom(ctx)
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if p := r.current; p != nil && p.id.AccountID == accountID {
		p.sent = true
		p.status = http.StatusOK
	}
}

// Observe the real response at the transport boundary. A local validation,
// client creation or proxy dial failure must not become an upstream sample.
func RecordAdaptiveHTTP(req *http.Request, accountID int64, resp *http.Response) {
	if req == nil || resp == nil {
		return
	}
	r := adaptiveFrom(req.Context())
	if r == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if p := r.current; p != nil && p.id.AccountID == accountID {
		p.status = resp.StatusCode
		p.sent = true
	}
}

func adaptiveOutcome(status int, incomplete bool, err error) string {
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, ErrUpstreamResponseBodyTooLarge) {
		return ""
	}
	var f *UpstreamFailoverError
	var frame *sseStreamErrorEventError
	if errors.As(err, &frame) {
		f = &UpstreamFailoverError{ResponseBody: []byte(frame.RawData)}
		incomplete = true
	} else {
		errors.As(err, &f)
	}
	if f != nil {
		if !f.ShouldReportAccountScheduleFailure() || f.ProtectionOrdinaryFallback || f.IsCredentialFailure() || f.ConnectionResetBeforeOutput {
			return ""
		}
		if f.StatusCode > 0 {
			status = f.StatusCode
		}
		if status == 401 || status == 403 || status == 402 || status == 400 {
			return ""
		}
		code := gjson.GetBytes(f.ResponseBody, "error.code").String()
		if code == "" {
			code = gjson.GetBytes(f.ResponseBody, "error.type").String()
		}
		switch strings.ToLower(code) {
		case "insufficient_quota", "billing_error", "invalid_api_key", "invalid_request_error", "permission_error", "content_policy_violation", "rate_limit_exceeded", "model_not_found", "insufficient_balance", "authentication_error":
			return ""
		case "deployment_overloaded", "model_capacity_exceeded", "shared_capacity_exceeded":
			return "shared_overload"
		case "server_overloaded", "overloaded_error", "overloaded":
			return "overload"
		}
		if f.RequestScopedTransient && status != 503 && status != 529 {
			return ""
		}
	}
	var readErr *openAIUpstreamStreamReadError
	if errors.Is(err, ErrOpenAIUpstreamStreamTruncated) || errors.As(err, &readErr) {
		incomplete = true
	}
	switch {
	case status == 503 || status == 529:
		return "overload"
	case status >= 500 && status < 600:
		return "failure"
	case status >= 200 && status < 300:
		if incomplete {
			return "failure"
		}
		if err == nil {
			return "success"
		}
	}
	return ""
}

func FinishAdaptiveAttempt(ctx context.Context, a *Account, result any, err error) {
	r := adaptiveFrom(ctx)
	if r == nil || a == nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	p := r.current
	if p == nil || p.id.AccountID != a.ID || !p.sent {
		return
	}
	incomplete, valid := false, false
	switch v := result.(type) {
	case *OpenAIForwardResult:
		if v != nil {
			if v.ClientDisconnect || v.ImageCount > 0 || v.AudioUsage != nil || v.VideoCount > 0 || v.Usage.ImageOutputTokens > 0 {
				p.sent = false
				return
			}
			incomplete, valid = !v.SucceededForScheduling(), true
			if v.CacheUsageEvidence != nil && v.CacheUsageEvidence.StreamIncomplete {
				incomplete = true
			}
		}
	case *ForwardResult:
		if v != nil {
			if v.ClientDisconnect || v.ImageCount > 0 {
				p.sent = false
				return
			}
			incomplete, valid = v.UpstreamIncomplete, true
			if v.CacheUsageEvidence != nil && v.CacheUsageEvidence.StreamIncomplete {
				incomplete = true
			}
		}
	}
	outcome := adaptiveOutcome(p.status, incomplete, err)
	if (outcome != "success" || valid) && outcome != "" && ctx.Err() == nil {
		// Freeze the accepted sample before another Key can replace the
		// same pool's admission generation, including between WS turns.
		p.a, p.outcome = a, outcome
		p.target = a.SchedulingConcurrencyTarget()
		p.generation = p.admittedGeneration
	}
	p.sent = false
}

// WS turns have their own accounting boundary. The admission callback can
// also fail locally, so require actual send evidence or a completed result.
func FinishAdaptiveWSTurn(ctx context.Context, a *Account, model string, result *OpenAIForwardResult, err error) {
	r := adaptiveFrom(ctx)
	if r == nil || a == nil {
		return
	}
	r.mu.Lock()
	pending := r.current
	sent := pending != nil && pending.id.AccountID == a.ID && pending.sent
	r.mu.Unlock()
	if !sent && result == nil {
		return
	}
	if !sent {
		if result.UpstreamModel != "" {
			model = result.UpstreamModel
		}
		r.register(ctx, a, model)
		markAdaptiveWSWritten(ctx, a.ID)
	}
	FinishAdaptiveAttempt(ctx, a, result, err)
	if err == nil {
		r.flush(ctx, false)
	}
}

func (r *adaptiveRequest) flush(parent context.Context, final bool) {
	r.boundary.Lock()
	defer r.boundary.Unlock()
	r.mu.Lock()
	current, reserved := r.current, r.reserved
	r.current, r.reserved = nil, nil
	r.closed = final || r.closed
	r.mu.Unlock()
	r.settle(parent, current)
	r.settle(parent, reserved)
}

func (r *adaptiveRequest) settle(parent context.Context, p *adaptiveAttempt) {
	if p == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(parent), 250*time.Millisecond)
	defer cancel()
	if p.stopRenew != nil {
		p.stopRenew()
	}
	outcome := p.outcome
	if outcome == "" {
		if p.token == "" {
			return
		}
		outcome = "cancel"
	}
	var health, capacity *AdaptiveState
	if r.health != nil {
		health = r.health.Observe(ctx, p.id, p.token, outcome, r.policy(p.a))
	}
	if r.capacity != nil && r.cfg.AdaptiveConcurrency && outcome != "cancel" {
		capacity = r.capacity.observeAdaptiveConcurrency(ctx, p.target, p.generation, outcome == "success", outcome == "shared_overload" || outcome == "overload" && !p.a.IsUpstreamBound())
	}
	for _, event := range []*AdaptiveState{health, capacity} {
		if event == nil {
			continue
		}
		if r.settings != nil && p.a.IsUpstreamBound() {
			if events, ok := r.settings.settingRepo.(interface {
				AppendAdaptiveEvent(context.Context, *Account, AdaptiveState) error
			}); ok {
				if err := events.AppendAdaptiveEvent(ctx, p.a, *event); err != nil {
					slog.WarnContext(ctx, "adaptive scheduling event write failed", "account_id", p.a.ID)
				}
			}
		}
		slog.InfoContext(ctx, "adaptive_scheduling.transition", "account_id", p.a.ID, "platform", p.a.Platform, "reason", event.Reason, "failures", event.Failures, "samples", event.Samples, "retry_after_seconds", event.RetryAfterSeconds, "previous_concurrency", event.PreviousConcurrency, "effective_concurrency", event.EffectiveConcurrency)
	}
}
