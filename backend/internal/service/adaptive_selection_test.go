package service

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

func adaptiveTestAccount(id int64, rate float64) *Account {
	configID := int64(20)
	return &Account{ID: id, Status: StatusActive, Schedulable: true, Platform: PlatformOpenAI, Type: AccountTypeAPIKey, UpstreamConfigID: &configID, UpstreamKeyID: &id, RateMultiplier: &rate, Credentials: map[string]any{"api_key": "fixture", "base_url": "https://example.invalid/api"}}
}
func TestAdaptiveIdentityIsolation(t *testing.T) {
	a := adaptiveTestAccount(1, 0.1)
	b := adaptiveTestAccount(2, 0.1)
	x := adaptiveIdentity(a, "mapped")
	require.NotEmpty(t, x.Route)
	require.Equal(t, x.Route, adaptiveIdentity(b, "mapped").Route)
	require.Equal(t, x.Key, adaptiveIdentity(b, "mapped").Key)
	b.Credentials["api_key"] = "another"
	require.NotEqual(t, x.Key, adaptiveIdentity(b, "mapped").Key)
	require.NotEqual(t, x.Route, adaptiveIdentity(b, "other").Route)
	b.Credentials["base_url"] = "https://example.invalid/other"
	require.NotEqual(t, x.Route, adaptiveIdentity(b, "mapped").Route)
	b.Credentials["base_url"] = "https://example.invalid/api"
	*b.UpstreamConfigID++
	require.NotEqual(t, x.Route, adaptiveIdentity(b, "mapped").Route)
	b.UpstreamKeyID = nil
	require.Empty(t, adaptiveIdentity(b, "mapped").Route)
	require.NotContains(t, x.Route, "example")
	require.NotContains(t, x.Key, "fixture")
}

func TestAdaptiveOutcomeAttribution(t *testing.T) {
	for _, tc := range []struct {
		status int
		body   string
		want   string
	}{
		{400, "", ""}, {401, "", ""}, {429, "", ""}, {503, "", "overload"}, {529, "", "overload"}, {502, "", "failure"},
		{503, `{"error":{"code":"insufficient_quota"}}`, ""}, {429, `{"error":{"code":"shared_capacity_exceeded"}}`, "shared_overload"},
	} {
		require.Equal(t, tc.want, adaptiveOutcome(tc.status, false, &UpstreamFailoverError{StatusCode: tc.status, ResponseBody: []byte(tc.body)}))
	}
	require.Empty(t, adaptiveOutcome(503, false, context.Canceled))
	require.Empty(t, adaptiveOutcome(503, false, &UpstreamFailoverError{Stage: GatewayFailureStageRequestCompatibility}))
	require.Empty(t, adaptiveOutcome(503, false, &UpstreamFailoverError{ConnectionResetBeforeOutput: true}))
	require.Empty(t, adaptiveOutcome(200, true, context.DeadlineExceeded))
	require.Equal(t, "failure", adaptiveOutcome(200, false, ErrOpenAIUpstreamStreamTruncated))
	require.Equal(t, "failure", adaptiveOutcome(200, false, newOpenAIUpstreamStreamReadError(errors.New("stream interrupted"))))
	require.Equal(t, "overload", adaptiveOutcome(200, false, &sseStreamErrorEventError{RawData: "{\"error\":{\"type\":\"overloaded_error\"}}"}))
	require.Empty(t, adaptiveOutcome(503, false, &UpstreamFailoverError{PluginAdmissionRejected: true}))
	require.Empty(t, adaptiveOutcome(0, false, errors.New("local proxy")))
	require.Equal(t, "failure", adaptiveOutcome(200, true, errors.New("unexpected EOF")))
	require.Equal(t, "success", adaptiveOutcome(200, false, nil))
}

func TestAdaptiveRequestRetryAndWS(t *testing.T) {
	f := newAdaptiveFixture(t)
	a := adaptiveTestAccount(1, 0.5)
	r := &adaptiveRequest{health: f.AdaptiveHealth, cfg: f.cfg, pending: make(map[int64]*adaptiveAttempt)}
	ctx := context.WithValue(f.ctx, adaptiveRequestKey{}, r)
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "https://example.invalid", nil)
	for _, code := range []int{503, 529, 200} {
		r.register(ctx, a, "mapped")
		RecordAdaptiveHTTP(req, a.ID, &http.Response{StatusCode: code})
		FinishAdaptiveAttempt(ctx, a, &OpenAIForwardResult{}, nil)
	}
	r.flush(ctx, false)
	id := adaptiveIdentity(a, "mapped")
	state := f.read(id)
	require.Equal(t, 1, state.Samples)
	require.Zero(t, state.Failures)
	require.False(t, state.RecentOverload)
	r.register(ctx, a, "mapped")
	FinishAdaptiveAttempt(ctx, a, nil, &UpstreamFailoverError{StatusCode: 503})
	r.flush(ctx, false)
	require.Equal(t, 1, f.read(id).Samples, "no real transport")
	FinishAdaptiveWSTurn(ctx, a, "mapped", &OpenAIForwardResult{}, nil)
	FinishAdaptiveWSTurn(ctx, a, "mapped", &OpenAIForwardResult{UpstreamIncomplete: true}, nil)
	require.Equal(t, 3, f.read(id).Samples)
	require.Equal(t, 1, f.read(id).Failures)
	r.flush(ctx, true)
	r.flush(ctx, true)
	require.Equal(t, 3, f.read(id).Samples)
}

func TestAdaptivePriceFallbackAndIsolation(t *testing.T) {
	cfg := DefaultAdaptiveSchedulingSettings()
	r := &adaptiveRequest{cfg: cfg}
	a := adaptiveTestAccount(1, 0.045)
	b := adaptiveTestAccount(2, 0.045)
	states := map[int64]AdaptiveState{1: {RecentOverload: true}, 2: {}}
	candidate := func(low bool) bool {
		_, allowed := adaptiveAlternatives(r, nil, "m", a, []Account{*a, *b}, states, nil, low, false)
		return len(allowed) == 1
	}
	require.True(t, candidate(false))
	for _, rate := range []float64{0.045000001, math.NaN(), math.Inf(1), -1} {
		b.RateMultiplier = &rate
		require.False(t, candidate(true))
	}
	b.RateMultiplier = nil
	require.False(t, candidate(false))
	b = adaptiveTestAccount(2, 0.01)
	at := time.Now()
	b.UpstreamStalePausedAt = &at
	require.False(t, candidate(true))
	b.UpstreamStalePausedAt = nil
	b.Schedulable = false
	require.False(t, candidate(true))
	b.Schedulable = true
	states[1] = AdaptiveState{}
	require.False(t, candidate(false))
	require.True(t, candidate(true))
	delete(states, 2)
	require.False(t, candidate(true), "unknown health is not evidence")
}

func TestAdaptiveSelectionReplay(t *testing.T) {
	f := newAdaptiveFixture(t)
	a := adaptiveTestAccount(1, 0.05)
	b := adaptiveTestAccount(2, 0.045)
	b.Credentials["base_url"] = "https://other.invalid"
	f.record(adaptiveIdentity(a, adaptiveModel(a, "m")), "overload", 1)
	r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth}
	for _, tc := range []struct {
		name                         string
		disabled, keep, sticky, full bool
		want                         int64
	}{
		{"enabled", false, false, true, false, 2},
		{"cache_locked", false, true, true, false, 1},
		{"unavailable", false, false, true, true, 1},
		{"rollback", true, false, false, false, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := f.ctx
			r.cfg.Enabled = !tc.disabled
			if tc.keep {
				ctx = context.WithValue(ctx, cacheGuardKeepKey{}, true)
			}
			releases, calls := 0, 0
			pick := func(ctx context.Context, excluded map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
				calls++
				adaptiveCapture(ctx, []Account{*a, *b})
				if tc.sticky {
					adaptiveSticky(ctx, 1)
				}
				sel := a
				if _, denied := excluded[a.ID]; denied {
					require.True(t, cacheGuardTentativeSelection(ctx))
					if tc.full {
						return nil, OpenAIAccountScheduleDecision{}, ErrNoAvailableAccounts
					}
					sel = b
				}
				return &AccountSelectionResult{Account: sel, Acquired: true, ReleaseFunc: func() { releases++ }}, OpenAIAccountScheduleDecision{}, nil
			}
			result, _, err := adaptiveSelect(ctx, r, nil, "m", nil, false, pick, nil, nil)
			require.NoError(t, err)
			require.Equal(t, tc.want, result.Account.ID)
			if tc.want == 2 {
				require.True(t, result.adaptiveTemporary)
				require.False(t, result.RequiresStickyAdmissionBinding())
			}
			if tc.disabled || tc.keep {
				require.Equal(t, 1, calls)
			}
			result.ReleaseFunc()
			if tc.want == 2 {
				require.Equal(t, 2, releases)
			} else {
				require.Equal(t, 1, releases)
			}
		})
	}
}

func TestAdaptiveProbeRateAndAnthropicAddress(t *testing.T) {
	a := adaptiveTestAccount(1, 0.1)
	a.Platform = PlatformAnthropic
	require.NotEmpty(t, adaptiveIdentity(a, "claude").Route)
	a.Platform = PlatformOpenAI
	a.UpstreamConfigID, a.UpstreamKeyID = nil, nil
	now := time.Now()
	a.Extra = map[string]any{UpstreamBillingProbeExtraKey: map[string]any{
		"status":      UpstreamBillingProbeStatusOK,
		"received_at": now.Add(-time.Minute).UTC().Format(time.RFC3339Nano),
		"fresh_until": now.Add(time.Hour).UTC().Format(time.RFC3339Nano),
		"data":        map[string]any{"billing_scope": "token", "resolved_rate_multiplier": 0.8, "peak_rate_enabled": false, "effective_rate_multiplier": 0.8},
	}}
	cost, known := adaptiveRate(a)
	require.True(t, known)
	require.Equal(t, 0.8, cost)
	a.Extra[UpstreamBillingProbeExtraKey].(map[string]any)["fresh_until"] = now.Add(-time.Second).UTC().Format(time.RFC3339Nano)
	_, known = adaptiveRate(a)
	require.False(t, known)
}

func TestAdaptiveHalfOpenRoutesUseOneRealAttempt(t *testing.T) {
	f := newAdaptiveFixture(t)
	a, b := adaptiveTestAccount(1, 0.1), adaptiveTestAccount(2, 0.1)
	b.Credentials["base_url"] = "https://alternative.invalid"
	id := adaptiveIdentity(a, adaptiveModel(a, "m"))
	f.record(id, "shared_overload", 3)
	f.advance(16)
	require.Equal(t, "half_open", f.read(id).RouteState)
	pick := func(ctx context.Context, excluded map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
		adaptiveCapture(ctx, []Account{*a, *b})
		chosen := a
		if _, skip := excluded[a.ID]; skip {
			chosen = b
		}
		return &AccountSelectionResult{Account: chosen, Acquired: true, ReleaseFunc: func() {}}, OpenAIAccountScheduleDecision{}, nil
	}
	for _, want := range []int64{1, 2} {
		r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, pending: make(map[int64]*adaptiveAttempt)}
		defer r.flush(f.ctx, true)
		result, _, err := adaptiveSelect(f.ctx, r, nil, "m", nil, false, pick, nil, nil)
		require.NoError(t, err)
		require.Equal(t, want, result.Account.ID)
		require.True(t, f.read(id).Probe)
	}
}

func TestAdaptiveLowRateRetryAndSessionCommit(t *testing.T) {
	f := newAdaptiveFixture(t)
	repo := &adaptiveSettingRepo{}
	settings := NewSettingService(repo, nil)
	cfg := f.cfg
	cfg.LowRateFirst = true
	settings.cacheAdaptiveSettings(cfg, time.Minute)
	r := &adaptiveRequest{cfg: cfg, health: f.AdaptiveHealth, settings: settings}
	a, b, c := adaptiveTestAccount(1, 0.5), adaptiveTestAccount(2, 0.01), adaptiveTestAccount(3, 0.1)
	var registered []int64
	calls := 0
	pick := func(ctx context.Context, excluded map[int64]struct{}) (*AccountSelectionResult, OpenAIAccountScheduleDecision, error) {
		calls++
		adaptiveCapture(ctx, []Account{*a, *b, *c})
		chosen := a
		if _, skip := excluded[a.ID]; skip {
			if _, skipB := excluded[b.ID]; !skipB {
				return nil, OpenAIAccountScheduleDecision{}, ErrNoAvailableAccounts
			}
			chosen = c
		}
		return &AccountSelectionResult{Account: chosen, Acquired: true, ReleaseFunc: func() {}}, OpenAIAccountScheduleDecision{}, nil
	}
	commit := func(result *AccountSelectionResult) error {
		registered = append(registered, result.Account.ID)
		return nil
	}
	result, _, err := adaptiveSelect(f.ctx, r, nil, "m", nil, false, pick, nil, commit)
	require.NoError(t, err)
	require.Equal(t, int64(3), result.Account.ID)
	require.Equal(t, 3, calls)
	require.Equal(t, []int64{3}, registered)
}

func TestAdaptiveTextMediaAndDisconnect(t *testing.T) {
	require.True(t, AdaptiveTextPayload("/v1/chat/completions", []byte("{\"modalities\":[\"text\"]}")))
	require.False(t, AdaptiveTextPayload("/v1/chat/completions", []byte("{\"modalities\":[\"text\",\"audio\"]}")))
	require.False(t, AdaptiveTextPayload("/v1/responses", []byte("{\"response\":{\"modalities\":[\"video\"]}}")))
	require.False(t, AdaptiveGeminiTextRequest([]byte("{\"generationConfig\":{\"responseModalities\":[\"IMAGE\"]}}"), "gemini"))
	require.True(t, AdaptiveGeminiTextRequest([]byte("{}"), "gemini"))
	require.False(t, AdaptiveGeminiTextRequest([]byte("{}"), "gemini-tts"))
	require.False(t, AdaptiveGeminiTextRequest([]byte("{\"generationConfig\":{\"responseModalities\":[\"AUDIO\"]}}"), "gemini"))
	f := newAdaptiveFixture(t)
	r := &adaptiveRequest{cfg: f.cfg, health: f.AdaptiveHealth, pending: make(map[int64]*adaptiveAttempt)}
	a := adaptiveTestAccount(1, 0.1)
	ctx := context.WithValue(f.ctx, adaptiveRequestKey{}, r)
	FinishAdaptiveWSTurn(ctx, a, "m", &OpenAIForwardResult{ClientDisconnect: true}, nil)
	FinishAdaptiveWSTurn(ctx, a, "m", &OpenAIForwardResult{ImageCount: 1}, nil)
	require.Zero(t, f.read(adaptiveIdentity(a, "m")).Samples)
}
