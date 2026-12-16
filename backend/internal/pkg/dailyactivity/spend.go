package dailyactivity

import (
	"context"
	"database/sql"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
)

const Shanghai = "Asia/Shanghai"

func ParseStartedAt(raw string) (time.Time, bool) {
	whole, fraction, _ := strings.Cut(strings.TrimSpace(raw), ".")
	seconds, err := strconv.ParseInt(whole, 10, 64)
	if err != nil || seconds < 0 || len(fraction) > 9 || strings.Trim(fraction, "0123456789") != "" {
		return time.Time{}, false
	}
	nanos, err := strconv.ParseInt((fraction + "000000000")[:9], 10, 64)
	if err != nil || (seconds == 0 && nanos == 0) {
		return time.Time{}, false
	}
	return time.Unix(seconds, nanos).UTC(), true
}

func FirstFullDay(start time.Time) time.Time {
	loc, err := time.LoadLocation(Shanghai)
	if err != nil {
		loc = time.FixedZone("CST", 8*60*60)
	}
	local := start.In(loc)
	day := time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, loc)
	if local.After(day) {
		day = day.AddDate(0, 0, 1)
	}
	return day.UTC()
}

func AggregateEnd(exclusiveDay time.Time) any {
	if timezone.Name() != Shanghai {
		return nil
	}
	return exclusiveDay.In(timezone.Location()).Format(time.DateOnly)
}

func SpendByDaySQL(startParam, endParam, firstFullDayParam, aggregateEndParam, thresholdParam, userParam int) string {
	userFilter := ""
	if userParam != 0 {
		userFilter = fmt.Sprintf("AND user_id=$%d", userParam)
	}
	return fmt.Sprintf(`
SELECT user_id, activity_date, MAX(amount) AS amount,
       FLOOR(MAX(amount) / $%[6]d::numeric) > FLOOR(COALESCE(MAX(amount) FILTER (WHERE durable), 0) / $%[6]d::numeric) AS save_floor
FROM (
  SELECT user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date AS activity_date,
         SUM(GREATEST(actual_cost, 0)) AS amount, FALSE AS durable
  FROM usage_logs
  WHERE created_at >= $%[1]d AND created_at < $%[2]d AND actual_cost < 'Infinity'::numeric %[5]s
  GROUP BY user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date
  UNION ALL
  SELECT user_id, bucket_date, GREATEST(user_spend, 0), TRUE
  FROM usage_dashboard_user_daily
  WHERE bucket_date >= ($%[3]d::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
    AND bucket_date < $%[4]d::date AND user_spend < 'Infinity'::numeric %[5]s
  UNION ALL
  SELECT user_id, bucket_date, GREATEST(daily.user_spend, 0) + late.spend_usd, FALSE
  FROM user_rate_discount_late_usage late
  LEFT JOIN usage_dashboard_user_daily daily USING (bucket_date, user_id)
  JOIN usage_dashboard_user_backfill_state coverage ON coverage.id=1 AND coverage.status='available'
    AND coverage.coverage_start <= (bucket_date::timestamp AT TIME ZONE 'Asia/Shanghai')
    AND coverage.coverage_end >= ((bucket_date + 1)::timestamp AT TIME ZONE 'Asia/Shanghai')
  WHERE bucket_date >= ($%[3]d::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
    AND bucket_date < $%[4]d::date AND late.spend_usd > 0 AND late.spend_usd < 'Infinity'::numeric
    AND (daily.user_spend IS NULL OR daily.user_spend < 'Infinity'::numeric) %[5]s
  UNION ALL
  SELECT user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date, SUM(GREATEST(user_spend, 0)), TRUE
  FROM usage_dashboard_user_hourly
  WHERE bucket_start >= $%[1]d AND bucket_start < $%[3]d
    AND user_spend < 'Infinity'::numeric
    AND bucket_start < ($%[4]d::date::timestamp AT TIME ZONE 'Asia/Shanghai') %[5]s
  GROUP BY user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date
  UNION ALL
  SELECT user_id, activity_date, amount, TRUE
  FROM activity_spend_floors
  WHERE covered_from >= $%[1]d AND covered_from < $%[2]d %[5]s
  UNION ALL
  SELECT user_id, ($%[1]d::timestamptz AT TIME ZONE 'Asia/Shanghai')::date, COUNT(*) * $%[6]d::numeric, FALSE
  FROM activity_draw_credits
  WHERE activity_type='spend_draw' AND source='threshold'
    AND created_at >= $%[1]d AND created_at < $%[3]d AND created_at < $%[2]d %[5]s
    AND created_at >= (
      SELECT updated_at FROM settings WHERE key='daily_activity_config'
        AND substring(value FROM '"consumption_draw_threshold"\s*:\s*([0-9]{1,8}(?:\.[0-9]{1,20})?)\s*[,}]')::numeric = $%[6]d::numeric
    )
  GROUP BY user_id
) sources
GROUP BY user_id, activity_date`, startParam, endParam, firstFullDayParam, aggregateEndParam, userFilter, thresholdParam)
}

const PendingSpendFloorsSQL = `COALESCE(json_agg(json_build_object('activity_date', activity_date, 'amount', amount)
         ORDER BY activity_date) FILTER (WHERE save_floor), '[]')::text`

func SaveSpendFloors(ctx context.Context, tx *sql.Tx, userID int64, start time.Time, floors string) error {
	if floors == "[]" {
		return nil
	}
	_, err := tx.ExecContext(ctx, `
INSERT INTO activity_spend_floors(user_id, activity_date, covered_from, amount)
SELECT $1, activity_date, GREATEST($2::timestamptz, activity_date::timestamp AT TIME ZONE 'Asia/Shanghai'), amount
FROM json_to_recordset($3::json) AS floors(activity_date date, amount numeric)
ORDER BY activity_date
ON CONFLICT (user_id, activity_date, covered_from) DO UPDATE SET amount=EXCLUDED.amount
WHERE activity_spend_floors.amount < EXCLUDED.amount`, userID, start, floors)
	return err
}
