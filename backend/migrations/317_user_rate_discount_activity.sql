-- Versioned site-wide consumption discounts.  The published and next-day
-- configurations are database-owned and shared by every application instance.
CREATE TABLE IF NOT EXISTS user_rate_discount_settings (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    active_tiers JSONB NOT NULL,
    active_version BIGINT NOT NULL CHECK (active_version > 0),
    pending_tiers JSONB NULL,
    pending_version BIGINT NULL,
    pending_effective_on DATE NULL,
    published_on DATE,
    coverage_reason VARCHAR(64) NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (
        (pending_tiers IS NULL AND pending_version IS NULL AND pending_effective_on IS NULL)
        OR (pending_tiers IS NOT NULL AND pending_version IS NOT NULL AND pending_version > active_version AND pending_effective_on IS NOT NULL)
    )
);

INSERT INTO user_rate_discount_settings (id, active_tiers, active_version)
VALUES (
    1,
    '[{"threshold_usd":200,"rate_percent":99},{"threshold_usd":500,"rate_percent":98},{"threshold_usd":1000,"rate_percent":97},{"threshold_usd":2000,"rate_percent":96},{"threshold_usd":5000,"rate_percent":95}]'::jsonb,
    1
)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS user_rate_discount_daily_snapshots (
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    qualification_date DATE NOT NULL,
    spend_usd NUMERIC(30, 10) NOT NULL,
    tier_threshold_usd NUMERIC(20, 10) NULL,
    next_tier_threshold_usd NUMERIC(20, 10),
    rate_percent NUMERIC(7, 4) CHECK (rate_percent >= 0 AND rate_percent <= 100),
    config_version BIGINT NOT NULL CHECK (config_version > 0),
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    next_refresh_at TIMESTAMPTZ NOT NULL,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, qualification_date),
    CHECK (window_start < window_end),
    CHECK ((tier_threshold_usd IS NULL) = (rate_percent IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_user_rate_discount_daily_date
    ON user_rate_discount_daily_snapshots (qualification_date DESC, user_id);

COMMENT ON TABLE user_rate_discount_settings IS
    'Versioned automatic consumption-discount settings with an atomically published next-day version.';
COMMENT ON TABLE user_rate_discount_daily_snapshots IS
    'Daily qualification freezes at publication. Late logs enter the next eligible window.';

-- The dashboard advances an exclusive, non-overlapping watermark. An insert
-- behind that watermark can never enter its daily sums. Account for just that
-- delta, without rewriting a published discount or an administrator's fields.
CREATE TABLE IF NOT EXISTS user_rate_discount_late_usage (
    bucket_date DATE NOT NULL,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    spend_usd NUMERIC(30,10) NOT NULL,
    PRIMARY KEY (bucket_date, user_id)
);

CREATE OR REPLACE FUNCTION capture_rate_discount_late_usage()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    watermark TIMESTAMPTZ;
BEGIN
    -- The aggregator takes FOR UPDATE before reading the raw interval. Sharing
    -- its lock once per batch orders concurrent inserts on either side of it.
    SELECT coverage_end INTO watermark FROM usage_dashboard_user_backfill_state
    WHERE id=1 AND status IN ('available', 'building', 'partial') FOR SHARE;
    IF watermark IS NOT NULL THEN
        INSERT INTO user_rate_discount_late_usage (bucket_date,user_id,spend_usd)
        SELECT (created_at AT TIME ZONE 'Asia/Shanghai')::date, user_id, SUM(actual_cost)
        FROM discount_inserts
        WHERE created_at < watermark AND actual_cost <> 0
          AND created_at >= ((statement_timestamp() AT TIME ZONE 'Asia/Shanghai')::date - 30)
                            AT TIME ZONE 'Asia/Shanghai'
        GROUP BY 1,2 ORDER BY 1,2
        ON CONFLICT (bucket_date,user_id) DO UPDATE
        SET spend_usd=user_rate_discount_late_usage.spend_usd + EXCLUDED.spend_usd;
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS usage_logs_discount_late ON usage_logs;
CREATE TRIGGER usage_logs_discount_late
AFTER INSERT ON usage_logs
REFERENCING NEW TABLE AS discount_inserts
FOR EACH STATEMENT EXECUTE FUNCTION capture_rate_discount_late_usage();
