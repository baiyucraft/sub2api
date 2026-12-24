package repository

import (
	"context"
	"database/sql"
	"fmt"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
)

// Both inputs are already scoped to the report window. Keep the attribution and
// pricing rules here so cards, detail buckets and site totals use the same rows.
const managedMonitorUsageJoin = `LEFT JOIN api_keys mk ON mk.id = ul.api_key_id AND mk.purpose = 'managed_monitor'`
const localMonitorLedger = `oc.source = 'channel_monitor' AND oc.reason = 'local_gateway_usage_pending' AND oc.request_id <> ''`
const managedMonitorTag = `ul.operational_monitor_id IS NOT NULL OR mk.id IS NOT NULL`
const usageStatsOperational = managedMonitorTag + ` OR mr.request_id IS NOT NULL`
const managedMonitorUsage = managedMonitorTag + ` OR EXISTS (
    SELECT 1 FROM upstream_operational_cost_entries oc
     WHERE ` + localMonitorLedger + ` AND oc.request_id = ul.request_id
)`
const businessCostSource = `source IN ('business', 'business_retry', 'live', 'external_search')`
const usageAccountBaseCostSQL = `COALESCE(ul.account_stats_cost, ul.total_cost)`
const usageAccountCostSQL = usageAccountBaseCostSQL + ` * COALESCE(ul.account_rate_multiplier, 1)`
const usageHasAccountCostSQL = `ul.request_type <> 5 AND NOT ul.upstream_cost_unknown
    AND NOT (COALESCE(ul.inbound_endpoint, '') = '/v1/images/batches' AND ul.account_stats_cost IS NULL)`

const operationalLedgerCostSQL = `CASE
    WHEN oc.source IN ('external_search', 'external_search_test', 'external_moderation')
    THEN CASE WHEN oc.currency = 'USD' AND (oc.status IN ('estimated', 'billed') OR oc.reason = 'missing_conversion')
              THEN oc.base_cost END
    WHEN oc.usage->'pricing'->>'basis' = 'effective_token_price' AND oc.account_rate_multiplier >= 0
         AND (oc.reason = 'missing_conversion' OR (oc.status = 'estimated' AND oc.to_cny_rate <> 1))
    THEN ROUND(oc.base_cost * oc.account_rate_multiplier, 12)
    ELSE COALESCE(oc.cost_cny, ` + legacyDeepSeekFlashProbeCostSQL + `) END`

var upstreamCostRows = upstreamCostRowsForWindow("$1", "$2")

func upstreamCostRowsForWindow(start, end string) string {
	return upstreamCostRowsForConfigWindow(start, end, "")
}

func upstreamCostRowsForConfigWindow(start, end, config string) string {
	usageScope, ledgerScope := "", ""
	if config != "" {
		usageScope = " AND ul.upstream_config_id = " + config
		ledgerScope = " AND oc.upstream_config_id = " + config
	}
	return `
cost_rows AS (
  SELECT ul.created_at occurred_at, ul.upstream_config_id config_id, ul.group_id,
         CASE WHEN ` + managedMonitorUsage + ` THEN 'channel_monitor' ELSE 'business' END source,
         CASE WHEN ` + managedMonitorUsage + ` THEN 0 ELSE ul.actual_cost END revenue,
         CASE WHEN ` + usageHasAccountCostSQL + ` THEN ` + usageAccountCostSQL + ` END cost,
         CASE WHEN ` + usageHasAccountCostSQL + ` THEN ` + usageAccountBaseCostSQL + ` END base_cost,
         false quota_only, ul.request_id, ul.first_token_ms, ul.duration_ms,
         COALESCE(NULLIF(TRIM(ul.requested_model), ''), NULLIF(TRIM(ul.model), ''), '-') model,
         TRUE usage_row
    FROM usage_logs ul ` + managedMonitorUsageJoin + `
   WHERE ul.created_at >= ` + start + ` AND ul.created_at < ` + end + usageScope + `
  UNION ALL
  SELECT oc.occurred_at, oc.upstream_config_id, oc.group_id, oc.source, 0, amounts.cost,
         CASE WHEN amounts.cost IS NOT NULL THEN
           CASE WHEN oc.source NOT IN ('external_search', 'external_search_test', 'external_moderation')
                THEN COALESCE(oc.base_cost, amounts.cost / NULLIF(oc.account_rate_multiplier, 0), amounts.cost)
                ELSE amounts.cost END END,
         oc.status = 'quota_only',
         oc.request_id, NULL, NULL, oc.model, FALSE
    FROM upstream_operational_cost_entries oc
    CROSS JOIN LATERAL (SELECT ` + operationalLedgerCostSQL + ` AS cost) amounts
   WHERE oc.occurred_at >= ` + start + ` AND oc.occurred_at < ` + end + ledgerScope + `
     AND NOT (` + localMonitorLedger + ` AND EXISTS (SELECT 1 FROM usage_logs ul WHERE ul.request_id = oc.request_id))
)`
}

// Project in the same order as costBreakdownDestinations.
const upstreamCostBreakdownProjection = `
  COALESCE(SUM(cost) FILTER (WHERE ` + businessCostSource + `), 0),
  COALESCE(SUM(cost) FILTER (WHERE NOT (` + businessCostSource + `)), 0),
  COUNT(*) FILTER (WHERE NOT (` + businessCostSource + `)),
  COUNT(*) FILTER (WHERE quota_only),
  COUNT(*) FILTER (WHERE config_id IS NULL),
  COALESCE(SUM(cost) FILTER (WHERE source = 'business_retry'), 0)`

func costBreakdownDestinations(costs *usagestats.UpstreamCostBreakdown) []any {
	return []any{
		&costs.BusinessCost, &costs.OperationalCost, &costs.OperationalAttempts,
		&costs.QuotaOnlyCount, &costs.UnattributedCount,
		&costs.BusinessRetryCost,
	}
}

const upstreamCostCoverageSQL = `(SELECT started_at FROM upstream_operational_cost_coverage WHERE id = 1)`
const upstreamCostReportsEnabledSQL = `COALESCE((SELECT reports_enabled FROM upstream_operational_cost_coverage WHERE id = 1), false)`

func (r *usageLogRepository) addUsageOperationalLedgerCosts(ctx context.Context, filters UsageLogFilters, costs *usagestats.AccountCostBreakdown) error {
	// An independent attempt has account, group and actual model attribution.
	// Customer and request-shape filters apply only to rows with gateway evidence.
	if filters.UserID != 0 || filters.APIKeyID != 0 || filters.RequestType != nil ||
		filters.Stream != nil || filters.NativeCompactionV2 != nil || filters.BillingType != nil ||
		filters.BillingMode != "" || filters.UpstreamModelMismatch != nil {
		return nil
	}
	var args []any
	// Only this sum can discard unpriced pending monitors. Their source,
	// reason and unknown status rule out all pricing fallbacks. Keep the
	// all-time gateway lookup behind CASE for attempts that can add cost.
	ledgerCondition := []string{"oc.status <> 'quota_only'", `CASE
    WHEN (` + localMonitorLedger + `) IS NOT TRUE THEN true
    WHEN oc.status = 'unknown' AND oc.cost_cny IS NULL THEN false
    ELSE NOT EXISTS (SELECT 1 FROM usage_logs ul WHERE ul.request_id = oc.request_id)
  END`}
	appendCondition := func(column, operator string, value any) {
		args = append(args, value)
		ledgerCondition = append(ledgerCondition, fmt.Sprintf("oc.%s %s $%d", column, operator, len(args)))
	}
	if filters.StartTime != nil {
		appendCondition("occurred_at", ">=", *filters.StartTime)
	}
	if filters.EndTime != nil {
		appendCondition("occurred_at", "<", *filters.EndTime)
	}
	if filters.AccountID > 0 {
		appendCondition("account_id", "=", filters.AccountID)
	}
	if filters.GroupID > 0 {
		appendCondition("group_id", "=", filters.GroupID)
	}
	if filters.UpstreamConfigID > 0 {
		appendCondition("upstream_config_id", "=", filters.UpstreamConfigID)
	}
	if requestID := strings.TrimSpace(filters.RequestID); requestID != "" {
		appendCondition("request_id", "=", requestID)
	}
	if strings.TrimSpace(filters.Model) != "" {
		appendCondition("model", "=", filters.Model)
	}
	query := `WITH cost_rows AS (
  SELECT NOT (` + businessCostSource + `) AS operational, ` + operationalLedgerCostSQL + ` AS amount_usd
    FROM upstream_operational_cost_entries oc ` + buildWhere(ledgerCondition) + `
)
SELECT COALESCE(SUM(amount_usd) FILTER (WHERE NOT operational), 0),
       COALESCE(SUM(amount_usd) FILTER (WHERE operational), 0)
  FROM cost_rows`

	var business, operational float64
	timing := usagestats.AdminTiming{Stage: "operational_cost_sum", Started: time.Now()}
	err := withUsageStatsSQL(ctx, r.sql, func(q sqlExecutor) error {
		return scanSingleRow(ctx, q, query, args, &business, &operational)
	})
	timing.RecordSingleRow(ctx, err)
	if err != nil {
		return fmt.Errorf("sum operational ledger costs: %w", err)
	}
	costs.USD.BusinessCost += business
	costs.USD.OperationalCost += operational
	return nil
}

func (r *usageLogRepository) GetUpstreamCostBreakdown(ctx context.Context, start, end time.Time) (*usagestats.UpstreamCostBreakdown, error) {
	costs := &usagestats.UpstreamCostBreakdown{}
	var coverage sql.NullTime
	var revenue float64
	dest := append(costBreakdownDestinations(costs), &coverage, &costs.ReportsEnabled, &revenue)
	query := `WITH ` + upstreamCostRows + ` SELECT ` + upstreamCostBreakdownProjection + `, ` + upstreamCostCoverageSQL + `, ` + upstreamCostReportsEnabledSQL + `, COALESCE(SUM(revenue), 0) FROM cost_rows`
	if err := scanSingleRow(ctx, r.sql, query, []any{start, end}, dest...); err != nil {
		return nil, err
	}
	costs.Finalize(revenue)
	if coverage.Valid {
		costs.CoverageStartedAt = &coverage.Time
	}
	return costs, nil
}

func (r *usageLogRepository) GetUpstreamCostTrend(ctx context.Context, start, end time.Time, granularity string) ([]usagestats.TrendDataPoint, error) {
	query := `WITH ` + upstreamCostRows + `
      SELECT to_char(occurred_at, $3), COALESCE(SUM(revenue), 0), ` + upstreamCostBreakdownProjection + `,
             ` + upstreamCostCoverageSQL + `, ` + upstreamCostReportsEnabledSQL + `
      FROM cost_rows GROUP BY 1 ORDER BY 1`
	rows, err := r.sql.QueryContext(ctx, query, start, end, safeDateFormat(granularity))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var points []usagestats.TrendDataPoint
	for rows.Next() {
		var point usagestats.TrendDataPoint
		var revenue float64
		var coverage sql.NullTime
		point.UpstreamCosts = &usagestats.UpstreamCostBreakdown{}
		dest := append([]any{&point.Date, &revenue}, costBreakdownDestinations(point.UpstreamCosts)...)
		dest = append(dest, &coverage, &point.UpstreamCosts.ReportsEnabled)
		if err := rows.Scan(dest...); err != nil {
			return nil, err
		}
		point.UpstreamCosts.Finalize(revenue)
		if coverage.Valid {
			point.UpstreamCosts.CoverageStartedAt = &coverage.Time
		}
		points = append(points, point)
	}
	return points, rows.Err()
}
