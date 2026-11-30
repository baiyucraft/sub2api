//go:build unit

package handler

import (
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestOpenAIResponsesStreamOnlyPartialUsageBillsOnceWithoutRecoveringHealth(t *testing.T) {
	const requestBody = `{"model":"gpt-5.4","stream":false,"input":"hello"}`
	const progress = `data: {"type":"response.in_progress","response":{"id":"resp_partial_usage","usage":{"input_tokens":12,"output_tokens":4}}}` + "\n\n"
	for name, passthrough := range map[string]bool{"native": false, "passthrough": true} {
		t.Run(name, func(t *testing.T) {
			health := &compatStreamUsageHealthRecorder{}
			service.SetGlobalUpstreamHealthEvidenceRecorder(health)
			t.Cleanup(func() { service.SetGlobalUpstreamHealthEvidenceRecorder(nil) })

			upstream := newAstraProCapturedUpstream(&http.Response{
				StatusCode: http.StatusOK,
				Header: http.Header{
					"Content-Type": {"text/event-stream"},
					"X-Request-Id": {"req_forced_stream_partial"},
				},
				Body: io.NopCloser(strings.NewReader(progress)),
			})
			configID, keyID := int64(2), int64(3)
			account := service.Account{
				ID: 1, Platform: service.PlatformOpenAI, Type: service.AccountTypeAPIKey,
				Status: service.StatusActive, Schedulable: true,
				UpstreamConfigID: &configID, UpstreamKeyID: &keyID,
				Credentials: map[string]any{"api_key": "test-key", "base_url": "https://upstream.example"},
				Extra: map[string]any{
					service.OpenAIResponsesStreamOnlyExtraKey: true,
					"openai_passthrough":                      passthrough,
				},
			}
			usageRepo := &openAIWSUsageHandlerUsageLogRepoStub{created: make(chan *service.UsageLog, 2)}
			billingRepo := &compatStreamUsageBillingRepo{}
			cfg := &config.Config{}
			billing := service.NewBillingCacheService(newHandlerInflightCache(100), nil, nil, nil, nil, nil, cfg, nil)
			t.Cleanup(billing.Stop)
			gateway := service.NewOpenAIGatewayService(
				&openAIWSUsageHandlerAccountRepoStub{account: account}, usageRepo, billingRepo, nil, nil, nil, nil, cfg,
				nil, nil, service.NewBillingService(cfg, nil), nil, billing, upstream, &service.DeferredService{},
				nil, nil, nil, nil, nil, nil, nil,
			)
			h := NewOpenAIGatewayHandler(gateway, service.NewConcurrencyService(nil), billing,
				service.NewAPIKeyService(nil, nil, nil, nil, nil, nil, cfg), nil, nil, nil, nil, cfg)
			c, recorder := newAstraProFailoverContext(t, requestBody)
			h.Responses(c)

			require.Equal(t, http.StatusBadGateway, recorder.Code, recorder.Body.String())
			require.Contains(t, recorder.Header().Get("Content-Type"), "application/json")
			require.True(t, gjson.ValidBytes(recorder.Body.Bytes()), "the client receives one complete JSON error")
			require.Equal(t, "upstream_error", gjson.GetBytes(recorder.Body.Bytes(), "error.type").String())
			_, _, bodies := upstream.snapshot()
			require.Len(t, bodies, 1)
			require.Equal(t, gjson.True, gjson.GetBytes(bodies[0], "stream").Type)

			health.mu.Lock()
			successes := health.successes
			health.mu.Unlock()
			require.Zero(t, successes, "partial usage cannot recover upstream health")

			billingRepo.mu.Lock()
			defer billingRepo.mu.Unlock()
			require.Len(t, billingRepo.commands, 1)
			require.Equal(t, 12, billingRepo.commands[0].InputTokens)
			require.Equal(t, 4, billingRepo.commands[0].OutputTokens)
			require.Len(t, usageRepo.created, 1)
		})
	}
}
