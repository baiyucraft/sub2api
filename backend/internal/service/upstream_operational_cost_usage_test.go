package service

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestOperationalCostUsageMatchesGatewayCounters(t *testing.T) {
	t.Run("OpenAI cache write and image counters", func(t *testing.T) {
		body := []byte(`{"usage":{"input_tokens":120,"output_tokens":30,"total_tokens":150,
			"input_tokens_details":{"image_tokens":40,"cached_tokens":30,"cached_tokens_details":{"image_tokens":15},
				"cache_write_tokens":20,"cache_write_tokens_details":{"ttl_30m_tokens":7,"ttl_12h_tokens":13}},
			"output_tokens_details":{"image_tokens":12,"reasoning_tokens":5}}}`)
		read := operationalUsageReader{entry: OperationalCostEntry{Protocol: "images"}}
		read.captureJSON(body)
		ordinary, ok := codexDirectImagesUsage(body)
		require.True(t, ok)
		require.Equal(t, ordinary.billingUsageTokens(), read.billingUsage().Tokens)
	})
	t.Run("Grok independent reasoning with split Chat usage", func(t *testing.T) {
		read := operationalUsageReader{entry: OperationalCostEntry{Protocol: "chat_completions"}, streaming: true}
		read.captureJSONEvent([]byte(`{"choices":[{}],"usage":{"prompt_tokens":32,"prompt_cache_hit_tokens":12}}`), "")
		read.captureJSONEvent([]byte(`{"choices":[],"usage":{"completion_tokens":9,"total_tokens":135,"completion_tokens_details":{"reasoning_tokens":94}}}`), "")
		got := read.billingUsage()
		require.True(t, got.Complete)
		require.Equal(t, UsageTokens{InputTokens: 20, CacheReadTokens: 12, OutputTokens: 103}, got.Tokens)
		require.Equal(t, 94, got.ReasoningTokens)
	})
	t.Run("Gemini image output counters", func(t *testing.T) {
		body := []byte(`{"usageMetadata":{"promptTokenCount":20,"cachedContentTokenCount":7,"candidatesTokenCount":9,
			"thoughtsTokenCount":5,"totalTokenCount":34,"candidatesTokensDetails":[{"modality":"IMAGE","tokenCount":6}]}}`)
		read := operationalUsageReader{entry: OperationalCostEntry{Protocol: "gemini"}}
		read.captureJSON(body)
		ordinary := extractGeminiUsage(body)
		require.NotNil(t, ordinary)
		require.Equal(t, UsageTokens{InputTokens: ordinary.InputTokens, CacheReadTokens: ordinary.CacheReadInputTokens,
			OutputTokens: ordinary.OutputTokens, ImageOutputTokens: ordinary.ImageOutputTokens}, read.billingUsage().Tokens)
	})
}
