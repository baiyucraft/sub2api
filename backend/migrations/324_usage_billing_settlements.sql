-- Durable asynchronous usage billing settlement queue.
-- The legacy usage_billing_dedup table remains the idempotency projection used
-- by the synchronous repository. This table stores the command and worker
-- lifecycle so pending charges survive a process restart.
CREATE TABLE IF NOT EXISTS usage_billing_settlements (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    request_id TEXT NOT NULL,
    api_key_id BIGINT NOT NULL,
    request_fingerprint VARCHAR(64) NOT NULL,
    operation_id VARCHAR(160) NOT NULL,
    command JSONB NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_until TIMESTAMPTZ,
    result JSONB,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT usage_billing_settlements_status_ck CHECK (status IN ('pending', 'processing', 'applied', 'failed')),
    CONSTRAINT usage_billing_settlements_request_uq UNIQUE (request_id, api_key_id),
    CONSTRAINT usage_billing_settlements_operation_uq UNIQUE (operation_id)
);
CREATE INDEX IF NOT EXISTS usage_billing_settlements_ready_idx
    ON usage_billing_settlements(status, available_at, id)
    WHERE status IN ('pending', 'processing');
CREATE INDEX IF NOT EXISTS usage_billing_settlements_user_created_idx
    ON usage_billing_settlements(user_id, created_at DESC);
