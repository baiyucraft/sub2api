CREATE TABLE IF NOT EXISTS upstream_operational_cost_entries (
    attempt_id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    source TEXT NOT NULL,
    account_id BIGINT,
    upstream_config_id BIGINT,
    upstream_key_id BIGINT,
    monitor_id BIGINT,
    group_id BIGINT,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT '',
    usage JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    cost_cny NUMERIC(30,12),
    base_cost NUMERIC(30,12),
    account_rate_multiplier NUMERIC(30,12),
    currency TEXT NOT NULL DEFAULT '',
    to_cny_rate NUMERIC(30,12),
    http_status INTEGER,
    request_id TEXT NOT NULL DEFAULT '',
    CONSTRAINT upstream_operational_cost_amount_matches_status CHECK (
        (status IN ('estimated', 'billed') AND cost_cny IS NOT NULL AND cost_cny >= 0)
        OR (status IN ('unknown', 'quota_only') AND cost_cny IS NULL)
    ),
    CONSTRAINT upstream_operational_cost_usage_object CHECK (jsonb_typeof(usage) = 'object')
);

CREATE INDEX IF NOT EXISTS idx_upstream_operational_cost_time
    ON upstream_operational_cost_entries (occurred_at DESC, attempt_id DESC);
CREATE INDEX IF NOT EXISTS idx_upstream_operational_cost_config_time
    ON upstream_operational_cost_entries (upstream_config_id, occurred_at DESC, attempt_id DESC)
    WHERE upstream_config_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_upstream_operational_cost_account_time
    ON upstream_operational_cost_entries (account_id, occurred_at DESC)
    WHERE account_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_upstream_operational_cost_gateway_request
    ON upstream_operational_cost_entries (request_id, account_id)
    WHERE source = 'live' OR (source = 'channel_monitor' AND reason = 'local_gateway_usage_pending');

CREATE TABLE IF NOT EXISTS upstream_operational_cost_coverage (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_at TIMESTAMPTZ NOT NULL,
    reports_enabled BOOLEAN NOT NULL DEFAULT FALSE
);

INSERT INTO upstream_operational_cost_coverage (id, started_at)
VALUES (1, clock_timestamp()) ON CONFLICT (id) DO NOTHING;

ALTER TABLE usage_logs ADD COLUMN IF NOT EXISTS operational_monitor_id BIGINT;
ALTER TABLE usage_logs ADD COLUMN IF NOT EXISTS upstream_cost_unknown BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE batch_image_jobs
    ADD COLUMN IF NOT EXISTS upstream_unit_price NUMERIC(20,10) CHECK (upstream_unit_price >= 0);

CREATE TABLE IF NOT EXISTS batch_image_usage_outbox (
    batch_id VARCHAR(64) PRIMARY KEY REFERENCES batch_image_jobs(batch_id) ON DELETE CASCADE,
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_batch_image_usage_outbox_due
    ON batch_image_usage_outbox (next_attempt_at, batch_id);
