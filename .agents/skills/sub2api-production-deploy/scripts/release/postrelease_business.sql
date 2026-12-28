BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL ROLE pg_read_all_data;
SET LOCAL search_path = pg_catalog, public;
SET LOCAL TIME ZONE 'Asia/Shanghai';
SET LOCAL statement_timeout = '5s';
SET LOCAL lock_timeout = '300ms';
SET LOCAL idle_in_transaction_session_timeout = '8s';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL jit = off;
SET LOCAL work_mem = '4MB';
SELECT (extract(epoch FROM now())*1000000)::bigint / CASE WHEN current_user='pg_read_all_data'
 AND current_setting('transaction_read_only')='on' AND NOT pg_is_in_recovery()
 AND current_setting('server_version_num')::int>=160000 AND :'live_at'::timestamptz<now()
 AND abs(extract(epoch FROM clock_timestamp())-:'app_time'::bigint)<=5 THEN 1 ELSE 0 END;

SELECT row_to_json(migrations) FROM (
WITH wanted(filename, digest) AS (VALUES
 ('317_user_rate_discount_activity.sql','0122a1b27ff0d7deb2ae4bedebf81f13ed5a906c0f552633eec4af38814bbdca'),
 ('318_activity_spend_floors.sql','0d35b795601f4734926b236dd6691b541cd8257613fa83215abe72bf23cd07b3'))
SELECT count(*) FILTER (WHERE m.checksum=w.digest) AS exact_migrations,
 count(*) FILTER (WHERE m.filename IS NULL) AS missing,
 count(*) FILTER (WHERE m.filename IS NOT NULL AND m.checksum IS DISTINCT FROM w.digest) AS altered,
 (SELECT count(*) FROM schema_migrations WHERE filename ~ '^(317|318)_') AS matching_names,
 (SELECT count(*) FROM unnest(ARRAY['user_rate_discount_settings','user_rate_discount_daily_snapshots',
 'user_rate_discount_late_usage','activity_spend_floors']) f WHERE to_regclass('public.'||f) IS NOT NULL) AS relations,
 EXISTS (SELECT FROM pg_trigger WHERE tgrelid=to_regclass('public.usage_logs') AND tgname='usage_logs_discount_late'
 AND tgtype=4 AND tgnewtable='discount_inserts' AND NOT tgisinternal AND tgenabled IN ('O','A') AND tgfoid=to_regprocedure('public.capture_rate_discount_late_usage()')) AS late_trigger,
 EXISTS (SELECT FROM pg_constraint c JOIN pg_index i ON i.indexrelid=c.conindid
 WHERE c.conrelid=to_regclass('public.activity_draw_credits') AND c.contype='u' AND i.indisvalid AND i.indisready AND NOT c.condeferrable
 AND pg_get_constraintdef(c.oid)='UNIQUE (user_id, activity_type, credit_index)') AS credit_key,
 current_setting('transaction_read_only')='on' AS read_only, :'live_at'::timestamptz<=now() AS time_valid
FROM wanted w LEFT JOIN schema_migrations m USING(filename)) migrations;

SELECT row_to_json(qualification) FROM (
WITH d AS (SELECT current_date AS today), cfg AS (
 SELECT today, s.*, COALESCE(b.status='available' AND b.coverage_start <= (today-30)::timestamptz
 AND b.coverage_end>=today::timestamptz,false) AS covered FROM d
 LEFT JOIN user_rate_discount_settings s ON s.id=1 LEFT JOIN usage_dashboard_user_backfill_state b ON b.id=1),
 tiers AS (SELECT t.*,lag(threshold_usd) OVER (ORDER BY ord) prev_threshold,
 lag(rate_percent) OVER (ORDER BY ord) prev_rate FROM cfg
 CROSS JOIN LATERAL jsonb_array_elements(active_tiers) WITH ORDINALITY items(item,ord)
 CROSS JOIN LATERAL jsonb_to_record(item) t(threshold_usd numeric,rate_percent numeric)),
 sample AS MATERIALIZED (SELECT * FROM user_rate_discount_daily_snapshots
 WHERE qualification_date=current_date ORDER BY user_id LIMIT 1001),
 checked AS (SELECT q.*, c.active_version, c.today, t.threshold_usd,t.rate_percent AS expected_rate,
 (SELECT min(threshold_usd) FROM tiers WHERE threshold_usd>q.spend_usd) AS expected_next
 FROM (SELECT * FROM sample ORDER BY user_id LIMIT 1000) q CROSS JOIN cfg c
 LEFT JOIN LATERAL (SELECT * FROM tiers WHERE threshold_usd<=q.spend_usd ORDER BY threshold_usd DESC LIMIT 1) t ON true)
SELECT CASE WHEN c.id IS NULL OR c.published_on IS DISTINCT FROM today OR NOT covered OR c.coverage_reason<>''
 OR c.pending_effective_on<=today OR (SELECT count(*) FROM tiers) NOT BETWEEN 1 AND 32
 OR EXISTS (SELECT FROM tiers WHERE threshold_usd IS NULL OR rate_percent IS NULL OR threshold_usd<=0
 OR threshold_usd>=10000000000 OR rate_percent NOT BETWEEN 0 AND 100 OR prev_threshold>=threshold_usd OR prev_rate<=rate_percent
 OR round(threshold_usd,4)<>threshold_usd OR round(rate_percent,4)<>rate_percent) THEN 'insufficient'
 WHEN NOT EXISTS (SELECT FROM sample) THEN 'no_sample' ELSE 'published' END AS publication,
 covered, (SELECT count(*) FROM checked) AS sampled, (SELECT count(*)>1000 FROM sample) AS capped,
 (SELECT count(*) FROM checked WHERE config_version<>active_version OR window_start<>(today-30)::timestamptz
 OR window_end<>today::timestamptz OR next_refresh_at<>(today+1)::timestamptz OR captured_at>now()
 OR tier_threshold_usd IS DISTINCT FROM threshold_usd OR rate_percent IS DISTINCT FROM expected_rate
 OR next_tier_threshold_usd IS DISTINCT FROM expected_next) AS inconsistent,
 (SELECT count(*) FROM checked WHERE rate_percent IS NOT NULL) AS qualified,
 (SELECT count(*) FROM (SELECT * FROM checked ORDER BY user_id LIMIT 32) e WHERE e.spend_usd IS DISTINCT FROM
    (SELECT coalesce(sum(v),0) FROM (
       SELECT user_spend v FROM usage_dashboard_user_daily WHERE user_id=e.user_id AND bucket_date>=current_date-30 AND bucket_date<current_date
       UNION ALL SELECT spend_usd FROM user_rate_discount_late_usage WHERE user_id=e.user_id AND bucket_date>=current_date-30 AND bucket_date<current_date
    ) totals)) AS now_differs_from_frozen_32 FROM cfg c) qualification;

SELECT row_to_json(billing) FROM (
WITH recent AS MATERIALIZED (
 SELECT id, user_id, group_id, created_at, billing_type, subscription_id, rate_multiplier, total_cost, actual_cost
 FROM usage_logs WHERE created_at>=greatest(:'live_at'::timestamptz,current_date::timestamptz,now()-interval '15 minutes')
 AND created_at<now() AND billing_type IN (0,1) AND (total_cost>0 OR actual_cost<>0)
 ORDER BY created_at DESC,id DESC LIMIT 501),
 priced AS (SELECT l.*,g.rate_multiplier AS base_rate,
 CASE WHEN g.id IS NULL OR u.id IS NULL THEN 'unknown'
 WHEN r.rate_percent IS NOT NULL THEN 'group_pct' WHEN r.rate_multiplier IS NOT NULL THEN 'group_fixed'
 WHEN u.default_group_rate_percent IS NOT NULL THEN 'user_pct'
 WHEN q.user_id IS NULL OR q.captured_at>l.created_at OR q.config_version<>s.active_version
 OR q.window_start<>(current_date-30)::timestamptz OR q.window_end<>current_date::timestamptz
 OR q.next_refresh_at<>(current_date+1)::timestamptz THEN 'unknown'
 WHEN q.rate_percent IS NOT NULL THEN 'frozen' ELSE 'base' END AS origin,
 coalesce(g.rate_multiplier*r.rate_percent/100,r.rate_multiplier,g.rate_multiplier*u.default_group_rate_percent/100,
          g.rate_multiplier*q.rate_percent/100,g.rate_multiplier) AS expected
 FROM (SELECT * FROM recent ORDER BY created_at DESC,id DESC LIMIT 500) l
 LEFT JOIN users u ON u.id=l.user_id AND u.deleted_at IS NULL
 LEFT JOIN groups g ON g.id=l.group_id AND g.deleted_at IS NULL
 LEFT JOIN user_group_rate_multipliers r ON r.user_id=u.id AND r.group_id=g.id
 LEFT JOIN user_rate_discount_settings s ON s.id=1 AND s.published_on=current_date AND s.coverage_reason=''
 LEFT JOIN user_rate_discount_daily_snapshots q ON q.user_id=u.id AND q.qualification_date=s.published_on)
SELECT k.kind,coalesce(origin,'no_sample') AS rate_basis, count(p.user_id) AS sampled,
 count(*) FILTER (WHERE p.actual_cost>0) AS positive_paid,
 count(*) FILTER (WHERE p.rate_multiplier=0 AND p.total_cost>0 AND p.actual_cost=0) AS explicit_zero,
 count(*) FILTER (WHERE (p.billing_type=1) IS DISTINCT FROM (p.subscription_id IS NOT NULL) AND p.user_id IS NOT NULL) AS type_conflicts,
 count(*) FILTER (WHERE origin<>'unknown' AND abs(rate_multiplier-expected)>0.000050001) AS rate_deltas,
 count(*) FILTER (WHERE actual_cost<0 OR total_cost<0 OR actual_cost>0 AND total_cost=0
 OR abs(actual_cost-total_cost*rate_multiplier)>abs(total_cost)*0.000050001+0.000000001) AS cost_deltas,
 (SELECT count(*)>500 FROM recent) AS capped
FROM (VALUES (0,'balance'),(1,'subscription')) k(code,kind) LEFT JOIN priced p ON p.billing_type=k.code
GROUP BY k.kind,origin ORDER BY 1,2) billing;

DECLARE sample NO SCROLL CURSOR FOR
WITH raw_cfg AS (
 SELECT (SELECT btrim(value) FROM settings WHERE key='daily_activity_started_at') AS epoch,
 (SELECT CASE WHEN pg_input_is_valid(value,'jsonb') THEN value::jsonb END FROM settings WHERE key='daily_activity_config') AS options,
 (SELECT updated_at FROM settings WHERE key='daily_activity_config') AS config_at,
 greatest(:'live_at'::timestamptz,current_date::timestamptz,now()-interval '30 minutes') AS observed_from),
 cfg AS (SELECT *,CASE WHEN epoch ~ '^[0-9]{1,10}([.][0-9]{1,9})?$'
 THEN CASE WHEN epoch::numeric>0 AND epoch::numeric=trunc(epoch::numeric,6) THEN to_timestamp(epoch::double precision) END END AS start_at,
 CASE WHEN options->>'consumption_draw_threshold' ~ '^[0-9]{1,8}([.][0-9]{1,20})?$'
 THEN (options->>'consumption_draw_threshold')::numeric END AS step FROM raw_cfg),
 bounds AS (SELECT *,CASE WHEN start_at=date_trunc('day',start_at) THEN start_at ELSE date_trunc('day',start_at)+interval '1 day' END AS first_day,
 (current_date+1)::timestamptz AS end_at,
 coalesce(start_at<=now() AND step>0 AND step<=10000000 AND options->'enabled'='true'::jsonb
 AND jsonb_typeof(options->'consumption_draw_threshold')='number'
 AND config_at<=observed_from AND observed_from<now() AND EXISTS (SELECT FROM user_rate_discount_settings
 WHERE id=1 AND published_on=current_date AND coverage_reason='')
 AND EXISTS (SELECT FROM usage_dashboard_user_backfill_state WHERE id=1 AND status='available'
 AND coverage_start<=(current_date-30)::timestamptz AND coverage_end>=current_date::timestamptz),false) AS usable FROM cfg),
 cohort AS MATERIALIZED (
 SELECT user_id AS uid,max(created_at) AS seen FROM (
 (SELECT user_id,created_at FROM activity_draw_credits WHERE activity_type='spend_draw' AND source='threshold'
 AND created_at>=greatest(:'live_at'::timestamptz,current_date::timestamptz,now()-interval '30 minutes')
 AND created_at<now() ORDER BY created_at DESC,user_id LIMIT 100)
 UNION ALL (SELECT user_id,created_at FROM usage_logs
 WHERE created_at>=greatest(:'live_at'::timestamptz,current_date::timestamptz,now()-interval '30 minutes')
 AND created_at<now() AND actual_cost>0 AND actual_cost<'Infinity'::numeric
 ORDER BY created_at DESC,user_id LIMIT 100)) e GROUP BY user_id ORDER BY max(created_at) DESC,user_id LIMIT 9)
SELECT row_to_json(part) FROM generate_series(0,7) AS offs(ix) CROSS JOIN LATERAL (
 WITH users_to_check AS MATERIALIZED (
 SELECT * FROM cohort CROSS JOIN bounds WHERE usable ORDER BY seen DESC,uid LIMIT 1 OFFSET offs.ix),
 tally AS MATERIALIZED (SELECT x.uid,spend.*,grants.*,
 floor(coalesce(raw.amount,0)/x.step)-floor(coalesce(raw.before_observed,0)/x.step) AS today_steps,
 raw.future_rows,
 EXISTS (SELECT FROM activity_draw_requests WHERE user_id=x.uid AND created_at>=x.observed_from AND created_at<now())
 OR EXISTS (SELECT FROM activity_reward_records WHERE user_id=x.uid AND status='credited'
 AND activity_type IN ('invite_draw','spend_draw','recharge_draw') AND created_at>=x.observed_from AND created_at<now())
 OR EXISTS (SELECT FROM activity_draw_credits WHERE user_id=x.uid AND consumed_at>=x.observed_from AND consumed_at<now())
 AS draw_seen
 FROM users_to_check x CROSS JOIN LATERAL (
 -- Reuse today's raw amount for the daily maximum and the observed crossings.
 SELECT sum(greatest(actual_cost,0)) AS amount,
 sum(actual_cost) FILTER (WHERE actual_cost>0 AND created_at<x.observed_from) AS before_observed,
 count(*) FILTER (WHERE actual_cost>0 AND created_at>=now()) AS future_rows
 FROM usage_logs WHERE user_id=x.uid AND created_at>=greatest(x.start_at,current_date::timestamptz)
 AND created_at<x.end_at AND actual_cost<'Infinity'::numeric
 ) raw CROSS JOIN LATERAL (
 SELECT coalesce(sum(floor(amount/x.step)),0) AS earned,
 coalesce(sum(floor(amount/x.step)) FILTER (WHERE activity_date<current_date),0) AS closed_earned,
 count(*) FILTER (WHERE save_floor) AS pending_floor_days FROM (
SELECT user_id, activity_date, MAX(amount) AS amount,
       FLOOR(MAX(amount) / x.step::numeric) > FLOOR(COALESCE(MAX(amount) FILTER (WHERE durable), 0) / x.step::numeric) AS save_floor
FROM (
  SELECT user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date AS activity_date,
         SUM(GREATEST(actual_cost, 0)) AS amount, FALSE AS durable
  FROM usage_logs
  WHERE created_at >= x.start_at AND created_at < current_date::timestamptz
    AND actual_cost < 'Infinity'::numeric AND user_id=x.uid
  GROUP BY user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date
  UNION ALL
  SELECT x.uid, current_date, raw.amount, FALSE WHERE raw.amount IS NOT NULL
  UNION ALL
  SELECT user_id, bucket_date, GREATEST(user_spend, 0), TRUE
  FROM usage_dashboard_user_daily
  WHERE bucket_date >= (x.first_day::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
    AND bucket_date < current_date::date AND user_spend < 'Infinity'::numeric AND user_id=x.uid
  UNION ALL
  SELECT user_id, bucket_date, GREATEST(daily.user_spend, 0) + late.spend_usd, FALSE
  FROM user_rate_discount_late_usage late
  LEFT JOIN usage_dashboard_user_daily daily USING (bucket_date, user_id)
  JOIN usage_dashboard_user_backfill_state coverage ON coverage.id=1 AND coverage.status='available'
    AND coverage.coverage_start <= (bucket_date::timestamp AT TIME ZONE 'Asia/Shanghai')
    AND coverage.coverage_end >= ((bucket_date + 1)::timestamp AT TIME ZONE 'Asia/Shanghai')
  WHERE bucket_date >= (x.first_day::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
    AND bucket_date < current_date::date AND late.spend_usd > 0 AND late.spend_usd < 'Infinity'::numeric
    AND (daily.user_spend IS NULL OR daily.user_spend < 'Infinity'::numeric) AND user_id=x.uid
  UNION ALL
  SELECT user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date, SUM(GREATEST(user_spend, 0)), TRUE
  FROM usage_dashboard_user_hourly
  WHERE bucket_start >= x.start_at AND bucket_start < x.first_day
    AND user_spend < 'Infinity'::numeric
    AND bucket_start < (current_date::date::timestamp AT TIME ZONE 'Asia/Shanghai') AND user_id=x.uid
  GROUP BY user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date
  UNION ALL
  SELECT user_id, activity_date, amount, TRUE
  FROM activity_spend_floors
  WHERE covered_from >= x.start_at AND covered_from < x.end_at AND user_id=x.uid
  UNION ALL
  SELECT user_id, (x.start_at::timestamptz AT TIME ZONE 'Asia/Shanghai')::date, COUNT(*) FILTER (WHERE created_at < x.observed_from) * x.step::numeric, FALSE
  FROM activity_draw_credits
  WHERE activity_type='spend_draw' AND source='threshold'
    AND created_at >= x.start_at AND created_at < x.first_day AND created_at < x.end_at AND user_id=x.uid
    AND created_at >= (
      SELECT updated_at FROM settings WHERE key='daily_activity_config'
        AND substring(value FROM '"consumption_draw_threshold"\s*:\s*([0-9]{1,8}(?:\.[0-9]{1,20})?)\s*[,}]')::numeric = x.step::numeric
    )
  GROUP BY user_id
) sources
GROUP BY user_id, activity_date
 ) AS daily) spend CROSS JOIN LATERAL (
 SELECT count(*) AS issued,count(*) FILTER (WHERE created_at<x.observed_from) AS prior,
 count(*) FILTER (WHERE created_at>=x.observed_from AND created_at<now() AND source='threshold') AS new_grants,
 count(*) FILTER (WHERE created_at>=x.observed_from AND source IS DISTINCT FROM 'threshold' OR created_at>=now()) AS mixed,
 count(*)-count(DISTINCT credit_index) AS duplicates FROM activity_draw_credits
 WHERE user_id=x.uid AND activity_type='spend_draw') grants),
 checked AS (SELECT *,mixed=0 AND future_rows=0 AND issued=earned AND pending_floor_days=0 AND duplicates=0 AS matched FROM tally)
 SELECT offs.ix AS batch,(SELECT usable FROM bounds) AS usable,(SELECT count(*)>8 FROM cohort) AS capped,
 count(*) AS sampled_users,
 count(*) FILTER (WHERE earned>prior) AS computed_gap_users,
 count(*) FILTER (WHERE new_grants>0) AS natural_grants_users,
 count(*) FILTER (WHERE matched AND earned-prior>=2 AND new_grants=earned-prior) AS multi_step_matched,
 count(*) FILTER (WHERE matched AND today_steps>=2 AND today_steps=new_grants) AS today_raw_multi_matched,
 count(*) FILTER (WHERE issued<earned) AS unmatched_short,
 count(*) FILTER (WHERE issued>earned) AS unmatched_over,
 count(*) FILTER (WHERE pending_floor_days>0) AS pending_floor,
 coalesce(sum(duplicates),0) AS duplicate_indices,
 count(*) FILTER (WHERE mixed>0 OR future_rows>0) AS ambiguous_users,
 coalesce(sum(greatest(earned-issued,0)),0) AS gap_credits,
 coalesce(sum(greatest(closed_earned-issued,0)),0) AS closed_day_gap_credits,
 count(*) FILTER (WHERE issued<earned AND draw_seen) AS gap_with_draw,
 count(*) FILTER (WHERE issued<earned AND today_steps>0) AS gap_with_today_crossing
 FROM checked) part;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
FETCH NEXT FROM sample;
CLOSE sample;
SELECT 1 / CASE WHEN clock_timestamp()::date=current_date THEN 1 ELSE 0 END;
ROLLBACK;
