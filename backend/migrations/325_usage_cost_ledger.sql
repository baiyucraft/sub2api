-- Stage 3 usage cost ledger dual-write.
-- usage_logs remains the source projection while this trigger appends
-- immutable posting and correction rows to cost_ledger in the same transaction.

CREATE TABLE IF NOT EXISTS usage_cost_ledger_revisions (
    usage_log_id BIGINT PRIMARY KEY REFERENCES usage_logs(id) ON DELETE CASCADE,
    revision BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS usage_cost_ledger_revisions_updated_idx
    ON usage_cost_ledger_revisions(updated_at DESC);
CREATE INDEX IF NOT EXISTS cost_ledger_usage_source_idx
    ON cost_ledger(source_type, source_id, category);

CREATE OR REPLACE FUNCTION sub2api_usage_account_cost(
    p_account_stats_cost NUMERIC,
    p_total_cost NUMERIC,
    p_account_rate_multiplier NUMERIC
) RETURNS NUMERIC
LANGUAGE SQL
IMMUTABLE
AS $$
    SELECT GREATEST(
        0::NUMERIC,
        COALESCE(NULLIF(p_account_stats_cost, 'NaN'::NUMERIC), NULLIF(p_total_cost, 'NaN'::NUMERIC), 0::NUMERIC)
        * COALESCE(NULLIF(p_account_rate_multiplier, 'NaN'::NUMERIC), 1::NUMERIC)
    )
$$;

CREATE OR REPLACE FUNCTION sub2api_record_usage_cost_ledger()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
    old_amount NUMERIC;
    new_amount NUMERIC;
    revision_no BIGINT;
    old_operation_id TEXT;
    new_operation_id TEXT;
    old_ledger_id BIGINT;
BEGIN
    IF TG_OP = 'INSERT' THEN
        new_amount := sub2api_usage_account_cost(NEW.account_stats_cost, NEW.total_cost, NEW.account_rate_multiplier);
        IF new_amount = 0 THEN
            RETURN NEW;
        END IF;

        INSERT INTO usage_cost_ledger_revisions (usage_log_id, revision)
        VALUES (NEW.id, 0)
        ON CONFLICT (usage_log_id) DO NOTHING;
        SELECT revision INTO revision_no
        FROM usage_cost_ledger_revisions
        WHERE usage_log_id = NEW.id;

        new_operation_id := format('usage-log:%s:revision:%s:posting', NEW.id, revision_no);
        INSERT INTO cost_ledger (
            user_id, category, amount, source_type, source_id, operation_id,
            status, effective_at, metadata
        ) VALUES (
            NEW.user_id, 'usage_account_cost', new_amount, 'usage_log', NEW.id,
            new_operation_id, 'posted', NEW.created_at,
            jsonb_build_object('usage_log_id', NEW.id, 'revision', revision_no)
        ) ON CONFLICT (operation_id) DO NOTHING;
        RETURN NEW;
    END IF;

    old_amount := sub2api_usage_account_cost(OLD.account_stats_cost, OLD.total_cost, OLD.account_rate_multiplier);
    new_amount := sub2api_usage_account_cost(NEW.account_stats_cost, NEW.total_cost, NEW.account_rate_multiplier);
    IF old_amount IS NOT DISTINCT FROM new_amount THEN
        RETURN NEW;
    END IF;

    INSERT INTO usage_cost_ledger_revisions (usage_log_id, revision)
    VALUES (NEW.id, 1)
    ON CONFLICT (usage_log_id) DO UPDATE
    SET revision = usage_cost_ledger_revisions.revision + 1,
        updated_at = NOW()
    RETURNING revision INTO revision_no;

    old_operation_id := format('usage-log:%s:revision:%s:posting', NEW.id, revision_no - 1);
    new_operation_id := format('usage-log:%s:revision:%s:posting', NEW.id, revision_no);

    SELECT id INTO old_ledger_id
    FROM cost_ledger
    WHERE operation_id = old_operation_id
    LIMIT 1;

    IF old_amount <> 0 THEN
        INSERT INTO cost_ledger (
            user_id, category, amount, source_type, source_id, operation_id,
            status, effective_at, metadata, reversal_of
        ) VALUES (
            OLD.user_id, 'usage_account_cost', -old_amount, 'usage_log', OLD.id,
            format('usage-log:%s:revision:%s:reversal', OLD.id, revision_no - 1),
            'reversed', NOW(),
            jsonb_build_object('usage_log_id', OLD.id, 'revision', revision_no - 1),
            old_ledger_id
        ) ON CONFLICT (operation_id) DO NOTHING;
    END IF;

    IF new_amount <> 0 THEN
        INSERT INTO cost_ledger (
            user_id, category, amount, source_type, source_id, operation_id,
            status, effective_at, metadata
        ) VALUES (
            NEW.user_id, 'usage_account_cost', new_amount, 'usage_log', NEW.id,
            new_operation_id, 'posted', NEW.created_at,
            jsonb_build_object('usage_log_id', NEW.id, 'revision', revision_no)
        ) ON CONFLICT (operation_id) DO NOTHING;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS usage_logs_cost_ledger_dual_write ON usage_logs;
CREATE TRIGGER usage_logs_cost_ledger_dual_write
AFTER INSERT OR UPDATE OF account_stats_cost, total_cost, account_rate_multiplier
ON usage_logs
FOR EACH ROW
EXECUTE FUNCTION sub2api_record_usage_cost_ledger();

CREATE OR REPLACE FUNCTION reconcile_usage_cost_ledger(
    p_start TIMESTAMPTZ,
    p_end TIMESTAMPTZ
) RETURNS TABLE (
    bucket_date DATE,
    usage_total NUMERIC,
    ledger_total NUMERIC,
    difference NUMERIC,
    matched BOOLEAN
)
LANGUAGE SQL
STABLE
AS $$
WITH usage_daily AS (
    SELECT
        (created_at AT TIME ZONE 'Asia/Shanghai')::DATE AS bucket_date,
        COALESCE(SUM(sub2api_usage_account_cost(account_stats_cost, total_cost, account_rate_multiplier)), 0)::NUMERIC AS usage_total
    FROM usage_logs
    WHERE created_at >= p_start AND created_at < p_end
    GROUP BY 1
), ledger_daily AS (
    SELECT
        (ul.created_at AT TIME ZONE 'Asia/Shanghai')::DATE AS bucket_date,
        COALESCE(SUM(cl.amount), 0)::NUMERIC AS ledger_total
    FROM cost_ledger cl
    JOIN usage_logs ul ON ul.id = cl.source_id
    WHERE cl.category = 'usage_account_cost'
      AND cl.source_type = 'usage_log'
      AND cl.status IN ('posted', 'reversed')
      AND ul.created_at >= p_start AND ul.created_at < p_end
    GROUP BY 1
), days AS (
    SELECT bucket_date FROM usage_daily
    UNION
    SELECT bucket_date FROM ledger_daily
)
SELECT
    days.bucket_date,
    COALESCE(usage_daily.usage_total, 0),
    COALESCE(ledger_daily.ledger_total, 0),
    COALESCE(ledger_daily.ledger_total, 0) - COALESCE(usage_daily.usage_total, 0),
    ABS(COALESCE(ledger_daily.ledger_total, 0) - COALESCE(usage_daily.usage_total, 0)) <= 0.00000001
FROM days
LEFT JOIN usage_daily USING (bucket_date)
LEFT JOIN ledger_daily USING (bucket_date)
ORDER BY days.bucket_date;
$$;
