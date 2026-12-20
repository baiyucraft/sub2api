-- Stage 3 accounting foundation. The opening snapshot anchors reconciliation while
-- wallet ledger dual writes are rolled out incrementally.
CREATE TABLE IF NOT EXISTS wallet_ledger_opening_balances (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE RESTRICT,
    balance NUMERIC(20, 8) NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source VARCHAR(64) NOT NULL DEFAULT 'migration-320',
    rule_version VARCHAR(64) NOT NULL DEFAULT 'wallet-ledger-opening-v1'
);

INSERT INTO wallet_ledger_opening_balances (user_id, balance)
SELECT id, balance
FROM users
ON CONFLICT (user_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS wallet_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    ledger_account VARCHAR(32) NOT NULL DEFAULT 'wallet',
    event_kind VARCHAR(32) NOT NULL,
    direction VARCHAR(8) NOT NULL,
    amount NUMERIC(20, 8) NOT NULL,
    currency VARCHAR(16) NOT NULL DEFAULT 'internal',
    effective_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source_type VARCHAR(64) NOT NULL,
    source_id BIGINT,
    parent_entry_id BIGINT REFERENCES wallet_ledger(id) ON DELETE RESTRICT,
    operation_id VARCHAR(128) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'posted',
    actor_type VARCHAR(32),
    actor_id BIGINT,
    reason VARCHAR(500) NOT NULL DEFAULT '',
    rule_version VARCHAR(64) NOT NULL DEFAULT 'wallet-ledger-v1',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    balance_before NUMERIC(20, 8),
    balance_after NUMERIC(20, 8),
    CONSTRAINT wallet_ledger_direction_ck CHECK (direction IN ('credit', 'debit')),
    CONSTRAINT wallet_ledger_amount_ck CHECK (amount >= 0),
    CONSTRAINT wallet_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed')),
    CONSTRAINT wallet_ledger_operation_uq UNIQUE (operation_id)
);

CREATE INDEX IF NOT EXISTS wallet_ledger_user_effective_idx
    ON wallet_ledger (user_id, effective_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS wallet_ledger_source_idx
    ON wallet_ledger (source_type, source_id);
CREATE INDEX IF NOT EXISTS wallet_ledger_status_effective_idx
    ON wallet_ledger (status, effective_at);

COMMENT ON TABLE wallet_ledger IS 'Append-only wallet ledger introduced for staged accounting dual writes';
COMMENT ON TABLE wallet_ledger_opening_balances IS 'Immutable wallet balance anchors captured before staged ledger dual writes';
COMMENT ON COLUMN wallet_ledger.operation_id IS 'Stable idempotency key for one wallet accounting event';
COMMENT ON COLUMN wallet_ledger.balance_before IS 'Balance snapshot observed by the posting transaction';
COMMENT ON COLUMN wallet_ledger.balance_after IS 'Balance snapshot returned by the posting transaction';