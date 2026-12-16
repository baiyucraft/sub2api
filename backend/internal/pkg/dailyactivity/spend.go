package dailyactivity

import (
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

func SpendByDaySQL(startParam, endParam, firstFullDayParam, aggregateEndParam, userParam int) string {
	userFilter := ""
	if userParam != 0 {
		userFilter = fmt.Sprintf("AND user_id=$%d", userParam)
	}
	return fmt.Sprintf(`
SELECT user_id, activity_date, MAX(amount) AS amount
FROM (
  SELECT user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date AS activity_date,
         SUM(GREATEST(actual_cost, 0)) AS amount
  FROM usage_logs
  WHERE created_at >= $%[1]d AND created_at < $%[2]d %[5]s
  GROUP BY user_id, (created_at AT TIME ZONE 'Asia/Shanghai')::date
  UNION ALL
  SELECT user_id, bucket_date, GREATEST(user_spend, 0)
  FROM usage_dashboard_user_daily
  WHERE bucket_date >= ($%[3]d::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
    AND bucket_date < $%[4]d::date %[5]s
  UNION ALL
  SELECT user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date, SUM(GREATEST(user_spend, 0))
  FROM usage_dashboard_user_hourly
  WHERE bucket_start >= $%[1]d AND bucket_start < $%[3]d
    AND bucket_start < ($%[4]d::date::timestamp AT TIME ZONE 'Asia/Shanghai') %[5]s
  GROUP BY user_id, (bucket_start AT TIME ZONE 'Asia/Shanghai')::date
) sources
GROUP BY user_id, activity_date`, startParam, endParam, firstFullDayParam, aggregateEndParam, userFilter)
}
