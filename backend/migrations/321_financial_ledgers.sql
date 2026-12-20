-- Stage 3 financial ledger surfaces. These append-only tables are introduced
-- alongside the legacy projections and populated incrementally by services.
CREATE TABLE IF NOT EXISTS cash_ledger (
    id BIGSERIAL PRIMARY KEY,
    order_id BIGINT,
    event_kind VARCHAR(32) NOT NULL,
    pay_amount NUMERIC(20, 8) NOT NULL DEFAULT 0,
    credited_amount NUMERIC(20, 8) NOT NULL DEFAULT 0,
    refund_amount NUMERIC(20, 8) NOT NULL DEFAULT 0,
    currency VARCHAR(16) NOT NULL DEFAULT 'CNY',
    status VARCHAR(16) NOT NULL DEFAULT 'posted',
    operation_id VARCHAR(128) NOT NULL UNIQUE,
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT cash_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed'))
);
CREATE INDEX IF NOT EXISTS cash_ledger_order_idx ON cash_ledger(order_id, effective_at DESC);

CREATE TABLE IF NOT EXISTS subscription_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    subscription_id BIGINT,
    event_kind VARCHAR(32) NOT NULL,
    quantity NUMERIC(20, 8) NOT NULL,
    source_type VARCHAR(64) NOT NULL,
    source_id BIGINT,
    operation_id VARCHAR(128) NOT NULL UNIQUE,
    status VARCHAR(16) NOT NULL DEFAULT 'posted',
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT subscription_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed'))
);
CREATE INDEX IF NOT EXISTS subscription_ledger_user_idx ON subscription_ledger(user_id, effective_at DESC);

CREATE TABLE IF NOT EXISTS affiliate_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    event_kind VARCHAR(32) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    amount NUMERIC(20, 8) NOT NULL,
    source_id BIGINT,
    operation_id VARCHAR(128) NOT NULL UNIQUE,
    status VARCHAR(16) NOT NULL DEFAULT 'posted',
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT affiliate_ledger_direction_ck CHECK (direction IN ('credit', 'debit')),
    CONSTRAINT affiliate_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed'))
);
CREATE INDEX IF NOT EXISTS affiliate_ledger_user_idx ON affiliate_ledger(user_id, effective_at DESC);

CREATE TABLE IF NOT EXISTS cost_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT,
    category VARCHAR(64) NOT NULL,
    amount NUMERIC(20, 8) NOT NULL,
    source_type VARCHAR(64) NOT NULL,
    source_id BIGINT,
    operation_id VARCHAR(128) NOT NULL UNIQUE,
    status VARCHAR(16) NOT NULL DEFAULT 'posted',
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    reversal_of BIGINT,
    CONSTRAINT cost_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed'))
);
ALTER TABLE cost_ledger ADD COLUMN IF NOT EXISTS reversal_of BIGINT;
CREATE INDEX IF NOT EXISTS cost_ledger_category_idx ON cost_ledger(category, effective_at DESC);
CREATE INDEX IF NOT EXISTS cost_ledger_reversal_idx ON cost_ledger(reversal_of);
