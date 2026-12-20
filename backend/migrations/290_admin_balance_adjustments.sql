-- 管理员余额调整分流。旧 admin_balance 记录保持 NULL，避免按备注回填历史语义。
ALTER TABLE redeem_codes
    ADD COLUMN IF NOT EXISTS adjustment_kind VARCHAR(16);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'redeem_codes_adjustment_kind_ck'
    ) THEN
        ALTER TABLE redeem_codes
            ADD CONSTRAINT redeem_codes_adjustment_kind_ck
            CHECK (adjustment_kind IS NULL OR adjustment_kind IN ('recharge', 'gift', 'adjustment'));
    END IF;
END $$;

-- 赠送成本必须唯一指向对应的管理员账务流水，重放不能产生第二条成本。
ALTER TABLE extra_cost_entries
    ADD COLUMN IF NOT EXISTS redeem_code_id BIGINT REFERENCES redeem_codes(id) ON DELETE RESTRICT;
CREATE UNIQUE INDEX IF NOT EXISTS extra_cost_entries_redeem_code_uq
    ON extra_cost_entries (redeem_code_id)
    WHERE redeem_code_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS extra_cost_entries_redeem_code_idx
    ON extra_cost_entries (redeem_code_id);
