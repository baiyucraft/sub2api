-- 使用不可重叠的机会序号范围保存预留，避免逐条更新全部机会。
ALTER TABLE activity_draw_requests
    ADD COLUMN IF NOT EXISTS first_credit_index BIGINT,
    ADD COLUMN IF NOT EXISTS last_credit_index BIGINT,
    ADD COLUMN IF NOT EXISTS settled_count INTEGER;

CREATE INDEX IF NOT EXISTS idx_activity_draw_requests_pending_range
    ON activity_draw_requests(user_id, activity_type, last_credit_index)
    WHERE settled_count < count AND last_credit_index IS NOT NULL;
