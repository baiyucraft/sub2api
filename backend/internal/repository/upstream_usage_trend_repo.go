package repository

import (
	"context"
	"database/sql"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/lib/pq"
)

type UpstreamUsageTrendQuerier interface {
	QueryContext(ctx context.Context, query string, args ...any) (*sql.Rows, error)
}

var upstreamUsageTrendSQL = `
	WITH params AS (
		SELECT
			$1::timestamptz AS start_time,
			$2::timestamptz AS end_time,
			$3::interval AS bucket_interval,
			$4::text AS bucket_unit,
			$5::bigint AS upstream_config_id,
			$6::bigint[] AS group_ids,
			CASE WHEN ` + upstreamCostReportsEnabledSQL + ` THEN $7::timestamptz - ($2::timestamptz - $1::timestamptz) ELSE $1::timestamptz END report_start,
			CASE WHEN ` + upstreamCostReportsEnabledSQL + ` THEN $7::timestamptz ELSE $2::timestamptz END report_end
	),
	buckets AS (
		SELECT generate_series(
			date_trunc(p.bucket_unit, p.report_start AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
			date_trunc(p.bucket_unit, (p.report_end - INTERVAL '1 microsecond') AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
			p.bucket_interval
		) AS bucket_start
		FROM params p
	), ` + upstreamCostRowsForWindow(`(SELECT report_start FROM params)`, `(SELECT report_end FROM params)`) + `,
	cost_buckets AS (
		SELECT date_trunc(p.bucket_unit, occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS bucket_start,
			COUNT(*) FILTER (WHERE usage_row AND source = 'business') requests,
			COALESCE(SUM(base_cost), 0) base_cost, COALESCE(SUM(revenue), 0) revenue,
			COALESCE(SUM(unconverted_cost), 0) unconverted_cost,
			` + upstreamCostBreakdownProjection + `
		FROM cost_rows CROSS JOIN params p
		WHERE (p.upstream_config_id IS NULL OR config_id = p.upstream_config_id)
		  AND (p.group_ids IS NULL OR group_id = ANY(p.group_ids))
		GROUP BY 1
	), attributed AS (
		SELECT
			date_trunc(p.bucket_unit, ul.created_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS bucket_start,
			(ul.upstream_config_id IS NULL AND a.upstream_config_id IS NOT NULL) AS legacy_attributed,
			COALESCE(ul.account_stats_cost, ul.total_cost) AS upstream_base_cost,
			COALESCE(ul.account_rate_multiplier, 1) AS account_rate_multiplier,
			ul.actual_cost AS billed_cost,
			CASE
				WHEN ul.upstream_cost_to_cny_rate > 0 THEN ul.upstream_cost_to_cny_rate
				ELSE NULL
			END AS cny_rate
		FROM usage_logs ul
		LEFT JOIN accounts a ON a.id = ul.account_id
		CROSS JOIN params p
		WHERE ul.created_at >= p.start_time
		  AND ul.created_at < p.end_time
		  AND COALESCE(ul.upstream_config_id, a.upstream_config_id) IS NOT NULL
		  AND (ul.account_id IS NULL OR ul.account_id <> 1)
		  AND (
			p.upstream_config_id IS NULL
			OR COALESCE(ul.upstream_config_id, a.upstream_config_id) = p.upstream_config_id
		  )
		  AND (
			p.group_ids IS NULL
			OR ul.group_id = ANY(p.group_ids)
		  )
	),
	aggregated AS (
		SELECT
			bucket_start,
			COUNT(*) AS requests,
			COALESCE(SUM(CASE WHEN cny_rate IS NOT NULL THEN upstream_base_cost * cny_rate ELSE 0 END), 0) AS upstream_base_cost,
			COALESCE(SUM(CASE WHEN cny_rate IS NOT NULL THEN upstream_base_cost * account_rate_multiplier * cny_rate ELSE 0 END), 0) AS upstream_cost,
			COALESCE(SUM(CASE WHEN cny_rate IS NOT NULL THEN billed_cost * cny_rate ELSE 0 END), 0) AS billed_cost,
			COALESCE(SUM(CASE WHEN cny_rate IS NULL THEN upstream_base_cost * account_rate_multiplier ELSE 0 END), 0) AS unconverted_cost
		FROM attributed
		GROUP BY bucket_start
	),
	totals AS (
		SELECT COUNT(*) FILTER (WHERE legacy_attributed) AS legacy_attributed_requests
		FROM attributed
	)
	SELECT
		b.bucket_start,
		COALESCE(a.requests, 0) AS requests,
		COALESCE(a.upstream_base_cost, 0) AS upstream_base_cost,
		COALESCE(a.upstream_cost, 0) AS upstream_cost,
		COALESCE(a.billed_cost, 0) AS billed_cost,
		COALESCE(a.billed_cost, 0) - COALESCE(a.upstream_cost, 0) AS gross_profit,
		COALESCE(a.unconverted_cost, 0) AS unconverted_cost,
		COALESCE(t.legacy_attributed_requests, 0) AS legacy_attributed_requests,
		COALESCE(cb.requests, 0), COALESCE(cb.base_cost, 0), COALESCE(cb.revenue, 0), COALESCE(cb.unconverted_cost, 0),
		COALESCE(cb.business_cost, 0), COALESCE(cb.operational_cost, 0), COALESCE(cb.operational_attempts, 0),
		COALESCE(cb.business_unpriced, 0), COALESCE(cb.operational_unpriced, 0), COALESCE(cb.quota_only_count, 0),
		COALESCE(cb.unattributed_count, 0), COALESCE(cb.business_retry_cost, 0), COALESCE(cb.business_retry_unpriced, 0),
		` + upstreamCostCoverageSQL + `, ` + upstreamCostReportsEnabledSQL + `
	FROM buckets b
	LEFT JOIN aggregated a ON a.bucket_start = b.bucket_start
	LEFT JOIN cost_buckets cb(bucket_start, requests, base_cost, revenue, unconverted_cost,
		business_cost, operational_cost, operational_attempts, business_unpriced, operational_unpriced,
		quota_only_count, unattributed_count, business_retry_cost, business_retry_unpriced) ON cb.bucket_start = b.bucket_start
	CROSS JOIN totals t
	ORDER BY b.bucket_start ASC
`

func QueryUpstreamUsageTrend(ctx context.Context, sqlq UpstreamUsageTrendQuerier, query usagestats.UpstreamUsageTrendQuery) (result *usagestats.UpstreamUsageTrend, err error) {
	spec, err := usagestats.ResolveUpstreamUsageTrendRange(query.Range, query.Now)
	if err != nil {
		return nil, err
	}

	interval := "1 day"
	if spec.BucketUnit == "hour" {
		interval = "1 hour"
	}
	rows, err := sqlq.QueryContext(
		ctx,
		upstreamUsageTrendSQL,
		spec.StartTime,
		spec.EndTime,
		interval,
		spec.BucketUnit,
		query.UpstreamConfigID,
		pq.Array(query.GroupIDs),
		query.Now.UTC(),
	)
	if err != nil {
		return nil, err
	}
	defer func() {
		if closeErr := rows.Close(); closeErr != nil && err == nil {
			err = closeErr
			result = nil
		}
	}()

	result = &usagestats.UpstreamUsageTrend{
		Range:    spec.Range,
		Currency: usagestats.UpstreamUsageTrendCurrency,
		StartAt:  spec.StartTime,
		EndAt:    spec.EndTime,
		Points:   make([]usagestats.UpstreamUsageTrendPoint, 0, spec.PointCount),
	}
	for rows.Next() {
		var (
			bucket time.Time
			point  usagestats.UpstreamUsageTrendPoint
			legacy int64
		)
		var coverage sql.NullTime
		var finance usagestats.UpstreamUsageTrendPoint
		costs := &usagestats.UpstreamCostBreakdown{}
		dest := []any{
			&bucket,
			&point.Requests,
			&point.UpstreamBaseCost,
			&point.UpstreamCost,
			&point.BilledCost,
			&point.GrossProfit,
			&point.UnconvertedCost,
			&legacy, &finance.Requests, &finance.UpstreamBaseCost, &finance.BilledCost, &finance.UnconvertedCost,
		}
		dest = append(dest, costBreakdownDestinations(costs)...)
		dest = append(dest, &coverage, &costs.ReportsEnabled)
		if err = rows.Scan(dest...); err != nil {
			return nil, err
		}
		costs.Finalize(finance.BilledCost)
		if coverage.Valid {
			costs.CoverageStartedAt = &coverage.Time
		}
		if costs.ReportsEnabled {
			point = finance
			point.UpstreamCost = costs.KnownTotalCost
			if costs.BusinessUnpricedCount == 0 {
				point.GrossProfit = finance.BilledCost - costs.BusinessCost
			}
			legacy = 0
			result.EndAt = query.Now.UTC()
			result.StartAt = result.EndAt.Add(-time.Duration(spec.PointCount) * spec.BucketInterval)
		}
		point.Costs = costs
		point.Bucket = bucket.UTC().Format(time.RFC3339)
		result.LegacyAttributedRequests = legacy
		result.Points = append(result.Points, point)
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

func (r *upstreamConfigRepository) GetUpstreamUsageTrend(ctx context.Context, configID int64, rangeName string, now time.Time) (*service.UpstreamUsageTrend, error) {
	return r.GetUpstreamUsageTrendWithGroups(ctx, configID, rangeName, now, nil)
}

func (r *upstreamConfigRepository) GetUpstreamUsageTrendWithGroups(ctx context.Context, configID int64, rangeName string, now time.Time, groupIDs []int64) (*service.UpstreamUsageTrend, error) {
	var configFilter *int64
	if configID > 0 {
		configFilter = &configID
	}
	trend, err := QueryUpstreamUsageTrend(ctx, r.client, usagestats.UpstreamUsageTrendQuery{
		UpstreamConfigID: configFilter,
		GroupIDs:         groupIDs,
		Range:            rangeName,
		Now:              now,
	})
	if err != nil {
		return nil, err
	}

	points := make([]service.UpstreamUsageTrendPoint, 0, len(trend.Points))
	for _, point := range trend.Points {
		points = append(points, service.UpstreamUsageTrendPoint{
			Bucket:           point.Bucket,
			Requests:         point.Requests,
			UpstreamBaseCost: point.UpstreamBaseCost,
			UpstreamCost:     point.UpstreamCost,
			BilledCost:       point.BilledCost,
			GrossProfit:      point.GrossProfit,
			UnconvertedCost:  point.UnconvertedCost,
			Costs:            point.Costs,
		})
	}
	return &service.UpstreamUsageTrend{
		Range:                    trend.Range,
		Currency:                 trend.Currency,
		StartAt:                  trend.StartAt,
		EndAt:                    trend.EndAt,
		LegacyAttributedRequests: trend.LegacyAttributedRequests,
		Points:                   points,
	}, nil
}
