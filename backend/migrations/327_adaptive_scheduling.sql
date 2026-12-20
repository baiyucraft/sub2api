-- Configuration only. A missing group override inherits low_rate_first.
-- Never replace an existing operator choice or the pool API-key breaker.
INSERT INTO settings (key, value, updated_at)
VALUES ('upstream_adaptive_scheduling',
        '{"enabled":true,"route_health":true,"account_breaker":true,"recent_overload":true,"low_rate_first":false,"adaptive_concurrency":false,"route_cooldown_seconds":15,"account_cooldown_seconds":60,"overload_seconds":60}',
        CURRENT_TIMESTAMP)
ON CONFLICT (key) DO NOTHING;
