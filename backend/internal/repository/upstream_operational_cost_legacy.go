package repository

// The November 30 rollout stored usage for the V4.1 Flash alias but could not
// resolve its price. Use the Flash price card in effect during that rollout
// and the rate captured on each attempt. Keep the original evidence available
// for diagnostics and make the adjustment independent of current pricing.
const legacyDeepSeekFlashProbeCostSQL = `CASE
  WHEN oc.occurred_at >= TIMESTAMPTZ '2026-11-30 00:00:00+08'
   AND oc.occurred_at < TIMESTAMPTZ '2026-12-01 09:08:00+08'
   AND oc.source IN ('health_probe', 'confidence_probe')
   AND oc.provider = 'deepseek' AND oc.model = 'deepseek-v4.1-flash'
   AND oc.protocol IN ('responses', 'chat_completions') AND oc.http_status = 200
   AND oc.status = 'unknown' AND oc.reason = 'missing_price' AND oc.cost_cny IS NULL
   AND oc.account_id IS NOT NULL AND oc.upstream_config_id IS NOT NULL AND oc.upstream_key_id IS NOT NULL
   AND oc.currency = 'CNY' AND oc.to_cny_rate = 1 AND oc.account_rate_multiplier >= 0
   AND oc.usage->'complete' = to_jsonb(true)
   AND jsonb_typeof(oc.usage->'tokens'->'InputTokens') = 'number'
   AND jsonb_typeof(oc.usage->'tokens'->'OutputTokens') = 'number'
   AND jsonb_typeof(oc.usage->'tokens'->'CacheReadTokens') = 'number'
  THEN (
    SELECT ROUND((tokens.input_count * 0.00000015 + tokens.output_count * 0.00000060
                  + tokens.cache_read_count * 0.000000003) * oc.account_rate_multiplier *
                 CASE WHEN EXTRACT(ISODOW FROM oc.occurred_at AT TIME ZONE 'Asia/Shanghai') <= 5
                       AND EXTRACT(HOUR FROM oc.occurred_at AT TIME ZONE 'UTC') IN (1, 2, 3, 6, 7, 8, 9)
                      THEN 2 ELSE 1 END, 12)
    FROM (VALUES ((oc.usage->'tokens'->>'InputTokens')::numeric,
                  (oc.usage->'tokens'->>'OutputTokens')::numeric,
                  (oc.usage->'tokens'->>'CacheReadTokens')::numeric)) tokens(input_count, output_count, cache_read_count)
    WHERE LEAST(tokens.input_count, tokens.output_count, tokens.cache_read_count) >= 0
      AND NOT EXISTS (
        SELECT 1 FROM jsonb_each((oc.usage->'tokens') - ARRAY['InputTokens', 'OutputTokens', 'CacheReadTokens']) extra
        WHERE extra.value <> '0'::jsonb
      )
  ) END`
