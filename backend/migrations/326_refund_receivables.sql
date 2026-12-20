-- Refund amounts that could not be clawed back from an insufficient wallet
-- balance are retained as explicit receivables instead of being silently lost.
CREATE TABLE IF NOT EXISTS refund_receivables (
    id BIGSERIAL PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES payment_orders(id) ON DELETE RESTRICT,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    operation_id VARCHAR(128) NOT NULL UNIQUE,
    refund_amount NUMERIC(20, 8) NOT NULL,
    deducted_amount NUMERIC(20, 8) NOT NULL,
    receivable_amount NUMERIC(20, 8) NOT NULL,
    currency VARCHAR(16) NOT NULL DEFAULT 'CNY',
    status VARCHAR(16) NOT NULL DEFAULT 'open',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    settled_at TIMESTAMPTZ,
    CONSTRAINT refund_receivables_amounts_ck CHECK (
        refund_amount >= 0 AND deducted_amount >= 0 AND receivable_amount >= 0
        AND deducted_amount + receivable_amount <= refund_amount + 0.00000001
    ),
    CONSTRAINT refund_receivables_status_ck CHECK (status IN ('open', 'settled', 'cancelled'))
);
CREATE INDEX IF NOT EXISTS refund_receivables_user_status_idx
    ON refund_receivables(user_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS refund_receivables_order_idx
    ON refund_receivables(order_id, created_at DESC);
