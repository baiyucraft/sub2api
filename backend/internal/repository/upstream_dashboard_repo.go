package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/timezone"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

func dashboardWindow(window service.UpstreamDashboardWindow, now time.Time) (time.Time, time.Time, string) {
	now = now.UTC()
	switch window {
	case service.UpstreamDashboardWindow1h:
		return now.Add(-time.Hour), now, "1h"
	case service.UpstreamDashboardWindowToday:
		return timezone.StartOfDay(now).UTC(), now, "today"
	case service.UpstreamDashboardWindow7d:
		return now.Add(-7 * 24 * time.Hour), now, "7d"
	case service.UpstreamDashboardWindow15d:
		return now.Add(-15 * 24 * time.Hour), now, "15d"
	case service.UpstreamDashboardWindow30d:
		return now.Add(-30 * 24 * time.Hour), now, "30d"
	default:
		return now.Add(-24 * time.Hour), now, "24h"
	}
}

// dashboardProbeNullableSelect keeps left-joined probe fields scan-safe when a
// config has no observations in the requested window (or no confidence v2 row).
const dashboardProbeNullableSelect = "COALESCE(p.latest_state,''),COALESCE(p.latest_reason,''),p.latest_observed_at,p.avg_ttft,p.avg_duration,COALESCE(p.confidence_samples,0),COALESCE(p.confidence_status,'')"

// dashboardUpstreamCostExpression keeps the dashboard cost basis aligned with
// the usage/trend aggregates: account_stats_cost is the base model cost and
// account_rate_multiplier is the request-time upstream account multiplier.
// Historical rows without a multiplier retain the documented 1.0 fallback.
const dashboardUpstreamCostExpression = "COALESCE(ul.account_stats_cost, ul.total_cost) * COALESCE(ul.account_rate_multiplier, 1) * ul.upstream_cost_to_cny_rate"

func (r *upstreamConfigRepository) GetUpstreamDashboard(ctx context.Context, filter service.UpstreamDashboardFilter) (*service.UpstreamDashboardResponse, error) {
	now := filter.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	start, end, normalizedWindow := dashboardWindow(filter.Window, now)
	where := []string{"c.deleted_at IS NULL"}
	args := []any{start, end}
	if p := strings.TrimSpace(filter.Provider); p != "" {
		args = append(args, p)
		where = append(where, fmt.Sprintf("c.provider = $%d", len(args)))
	}
	if q := strings.TrimSpace(filter.Search); q != "" {
		args = append(args, "%"+q+"%")
		where = append(where, fmt.Sprintf("(c.name ILIKE $%d OR c.site_url ILIKE $%d)", len(args), len(args)))
	}
	if filter.ConfigID > 0 {
		args = append(args, filter.ConfigID)
		where = append(where, fmt.Sprintf("c.id = $%d", len(args)))
	}
	query := fmt.Sprintf(`
WITH candidates AS MATERIALIZED (
  SELECT c.id,c.name,c.provider,c.site_url,c.scheduling_enabled,c.status
    FROM upstream_configs c WHERE %[1]s
), report_options AS (
  SELECT %[2]s AS reports_enabled
), scoped_usage AS MATERIALIZED (
  SELECT ul.upstream_config_id AS config_id,
         CASE WHEN ro.reports_enabled THEN ul.upstream_config_id ELSE COALESCE(ul.upstream_config_id, a.upstream_config_id) END AS usage_config_id,
         ul.request_id, ul.actual_cost, ul.first_token_ms, ul.duration_ms, ul.upstream_cost_to_cny_rate,
         %[3]s AS managed_monitor,
         CASE WHEN %[4]s THEN %[5]s END AS cost,
         %[6]s AS legacy_cost
    FROM usage_logs ul
    LEFT JOIN accounts a ON a.id = ul.account_id AND ul.upstream_config_id IS NULL
    %[7]s
    CROSS JOIN report_options ro
   WHERE ul.created_at >= $1 AND ul.created_at < $2
     AND (ul.upstream_config_id IN (SELECT id FROM candidates)
       OR (NOT ro.reports_enabled AND ul.upstream_config_id IS NULL AND a.upstream_config_id IN (SELECT id FROM candidates)))
), cost_rows AS (
  SELECT u.config_id, CASE WHEN u.managed_monitor THEN 'channel_monitor' ELSE 'business' END source,
         CASE WHEN u.managed_monitor THEN 0 ELSE u.actual_cost END revenue, u.cost, false quota_only
    FROM scoped_usage u WHERE u.config_id IS NOT NULL
  UNION ALL
  SELECT oc.upstream_config_id, oc.source, 0, %[8]s, oc.status = 'quota_only'
    FROM upstream_operational_cost_entries oc
   WHERE oc.upstream_config_id IN (SELECT id FROM candidates)
     AND oc.occurred_at >= $1 AND oc.occurred_at < $2
     AND NOT (%[9]s AND EXISTS (SELECT 1 FROM usage_logs ul WHERE ul.request_id = oc.request_id))
), financials AS (
  SELECT config_id, SUM(revenue) revenue, %[10]s FROM cost_rows
   WHERE config_id IS NOT NULL GROUP BY config_id
), usage AS (
  SELECT u.usage_config_id config_id,
         COUNT(DISTINCT u.request_id) requests,
         COALESCE(SUM(u.actual_cost),0) revenue,
         CASE WHEN COUNT(*) FILTER (WHERE u.upstream_cost_to_cny_rate IS NULL OR u.upstream_cost_to_cny_rate <= 0) > 0 THEN NULL
              ELSE SUM(u.legacy_cost) END upstream_cost,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY NULLIF(u.first_token_ms,0)) FILTER (WHERE u.first_token_ms > 0) p50_ttft,
         percentile_cont(0.95) WITHIN GROUP (ORDER BY NULLIF(u.first_token_ms,0)) FILTER (WHERE u.first_token_ms > 0) p95_ttft,
         percentile_cont(0.5) WITHIN GROUP (ORDER BY NULLIF(u.duration_ms,0)) FILTER (WHERE u.duration_ms > 0) p50_latency,
         percentile_cont(0.95) WITHIN GROUP (ORDER BY NULLIF(u.duration_ms,0)) FILTER (WHERE u.duration_ms > 0) p95_latency
    FROM scoped_usage u CROSS JOIN report_options ro
   WHERE NOT ro.reports_enabled OR NOT u.managed_monitor
   GROUP BY 1
), error_rows AS (
  SELECT DISTINCT ON (COALESCE(NULLIF(e.request_id, ''), e.id::text))
         e.account_id,e.request_id,e.api_key_id,e.upstream_status_code,e.status_code,e.error_type,e.network_error_type
    FROM ops_error_logs e
   WHERE e.created_at >= $1 AND e.created_at < $2
   ORDER BY COALESCE(NULLIF(e.request_id, ''), e.id::text), e.created_at DESC, e.id DESC
), errors AS (
  SELECT a.upstream_config_id config_id,
         COUNT(*) failed,
         COUNT(*) FILTER (WHERE COALESCE(e.upstream_status_code,e.status_code)=429) err429,
         COUNT(*) FILTER (WHERE COALESCE(e.upstream_status_code,e.status_code) >= 500) err5xx,
         COUNT(*) FILTER (WHERE e.error_type ILIKE '%%timeout%%' OR e.network_error_type ILIKE '%%timeout%%') timeouts,
         COUNT(*) FILTER (WHERE e.error_type ILIKE '%%auth%%' OR e.error_type ILIKE '%%config%%' OR COALESCE(e.upstream_status_code,e.status_code) IN (401,403)) auth_errors
    FROM error_rows e JOIN accounts a ON a.id = e.account_id
    JOIN candidates c ON c.id = a.upstream_config_id CROSS JOIN report_options ro
   WHERE NOT EXISTS (SELECT 1 FROM usage_logs ul WHERE ul.request_id = e.request_id AND ul.created_at >= $1 AND ul.created_at < $2)
     AND (NOT ro.reports_enabled OR NOT EXISTS (SELECT 1 FROM api_keys k WHERE k.id = e.api_key_id AND k.purpose = 'managed_monitor'))
   GROUP BY a.upstream_config_id
), account_counts AS (
  SELECT upstream_config_id config_id, COUNT(*) account_count,
         COUNT(*) FILTER (WHERE status='active' AND schedulable=true AND (temp_unschedulable_until IS NULL OR temp_unschedulable_until <= NOW())) schedulable_count,
         COUNT(*) FILTER (WHERE temp_unschedulable_until > NOW()) temp_unschedulable_count
    FROM accounts WHERE deleted_at IS NULL AND upstream_config_id IN (SELECT id FROM candidates) GROUP BY upstream_config_id
), probes AS (
  SELECT upstream_config_id config_id, COUNT(*) samples,
         COUNT(*) FILTER (WHERE state IN ('healthy','operational','success')) healthy_samples,
         (array_agg(state ORDER BY observed_at DESC))[1] latest_state,
         (array_agg(reason ORDER BY observed_at DESC))[1] latest_reason,
         (array_agg(observed_at ORDER BY observed_at DESC))[1] latest_observed_at,
         AVG(NULLIF(ttft_ms,0)) FILTER (WHERE ttft_ms > 0) avg_ttft,
         AVG(NULLIF(duration_ms,0)) FILTER (WHERE duration_ms > 0) avg_duration,
         COUNT(*) FILTER (WHERE confidence_prompt_version='openai-juice-multiprobe-v2') confidence_samples,
         (array_agg(confidence_status ORDER BY observed_at DESC) FILTER (WHERE confidence_prompt_version='openai-juice-multiprobe-v2'))[1] confidence_status
    FROM upstream_health_observations WHERE observed_at >= $1 AND observed_at < $2
      AND upstream_config_id IN (SELECT id FROM candidates) GROUP BY upstream_config_id
), balance_latest AS (
  SELECT DISTINCT ON (upstream_config_id)
         upstream_config_id config_id, balance_cny, observed_at,
         CASE WHEN balance_cny IS NULL THEN 'currency_unavailable'
              WHEN observed_at < $2 - INTERVAL '24 hours' THEN 'stale_snapshot'
              ELSE '' END unavailable_reason
    FROM upstream_balance_snapshots
   WHERE observed_at <= $2 AND upstream_config_id IN (SELECT id FROM candidates)
   ORDER BY upstream_config_id, observed_at DESC, id DESC
), incidents AS (
  SELECT upstream_config_id config_id,
         COUNT(*) FILTER (WHERE status NOT IN ('resolved','closed')) open_count
    FROM upstream_incidents
   WHERE upstream_config_id IN (SELECT id FROM candidates)
   GROUP BY upstream_config_id
), rate_changes AS (
  SELECT DISTINCT ON (upstream_config_id)
         upstream_config_id config_id, occurred_at,
         CASE WHEN jsonb_typeof(COALESCE(payload->'old_rate', payload->'old_effective_rate')) = 'number'
              THEN (COALESCE(payload->>'old_rate', payload->>'old_effective_rate'))::double precision END old_rate,
         CASE WHEN jsonb_typeof(COALESCE(payload->'new_rate', payload->'new_effective_rate')) = 'number'
              THEN (COALESCE(payload->>'new_rate', payload->>'new_effective_rate'))::double precision END new_rate
    FROM upstream_events
   WHERE event_type IN ('recharge_rate_changed','key_rate_changed','key_effective_rate_changed','key_actual_rate_changed')
     AND occurred_at <= $2
     AND upstream_config_id IN (SELECT id FROM candidates)
     ORDER BY upstream_config_id, occurred_at DESC, id DESC
), balance_settings AS (
  SELECT COALESCE((SELECT CASE WHEN trim(value) ~ '^[+-]?[0-9]+([.][0-9]+)?$' THEN trim(value)::double precision ELSE 0 END FROM settings WHERE key = 'upstream_balance_low_threshold_cny' LIMIT 1), 0) threshold_cny
)
			SELECT c.id,c.name,c.provider,c.site_url,COALESCE(c.scheduling_enabled,true),c.status,
       COALESCE(u.requests,0),COALESCE(ae.failed,0),COALESCE(ae.err429,0),COALESCE(ae.err5xx,0),COALESCE(ae.timeouts,0),COALESCE(ae.auth_errors,0),
       u.revenue,u.upstream_cost,u.p50_ttft,u.p95_ttft,u.p50_latency,u.p95_latency,
	       COALESCE(ac.account_count,0),COALESCE(ac.schedulable_count,0),COALESCE(ac.temp_unschedulable_count,0),
	       bl.balance_cny,bl.observed_at,COALESCE(bl.unavailable_reason,'no_snapshot'),bs.threshold_cny,
	       COALESCE(inc.open_count,0),rc.occurred_at,rc.old_rate,rc.new_rate,
	       COALESCE(p.samples,0),COALESCE(p.healthy_samples,0),%[11]s,
	       COALESCE(f.revenue,0),COALESCE(f.business_cost,0),COALESCE(f.operational_cost,0),
	       COALESCE(f.operational_attempts,0),
	       COALESCE(f.quota_only_count,0),COALESCE(f.unattributed_count,0),
	       COALESCE(f.business_retry_cost,0),%[12]s,ro.reports_enabled
	  FROM candidates c CROSS JOIN balance_settings bs CROSS JOIN report_options ro
	  LEFT JOIN financials f(config_id,revenue,business_cost,operational_cost,operational_attempts,quota_only_count,unattributed_count,business_retry_cost) ON f.config_id=c.id
	  LEFT JOIN usage u ON u.config_id=c.id LEFT JOIN errors ae ON ae.config_id=c.id LEFT JOIN account_counts ac ON ac.config_id=c.id LEFT JOIN probes p ON p.config_id=c.id
	  LEFT JOIN balance_latest bl ON bl.config_id=c.id LEFT JOIN incidents inc ON inc.config_id=c.id LEFT JOIN rate_changes rc ON rc.config_id=c.id
 ORDER BY c.name,c.id`, strings.Join(where, " AND "), upstreamCostReportsEnabledSQL,
		managedMonitorUsage, usageHasAccountCostSQL, usageAccountCostSQL, dashboardUpstreamCostExpression,
		managedMonitorUsageJoin, operationalLedgerCostSQL, localMonitorLedger, upstreamCostBreakdownProjection,
		dashboardProbeNullableSelect, upstreamCostCoverageSQL)

	rows, err := r.client.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := &service.UpstreamDashboardResponse{Window: normalizedWindow, StartAt: start, EndAt: end, Items: []service.UpstreamDashboardCard{}}
	for rows.Next() {
		var c service.UpstreamDashboardCard
		var enabled bool
		var configStatus string
		var revenue, cost sql.NullFloat64
		var p50ttft, p95ttft, p50lat, p95lat sql.NullFloat64
		var samples, healthy, confidence int64
		var latestAt sql.NullTime
		var avgTTFT, avgDuration sql.NullFloat64
		var balance sql.NullFloat64
		var balanceAt sql.NullTime
		var balanceReason string
		var balanceThreshold sql.NullFloat64
		var openIncidents int64
		var rateChangeAt sql.NullTime
		var oldRate, newRate sql.NullFloat64
		var financeRevenue float64
		var coverage sql.NullTime
		costs := &usagestats.UpstreamCostBreakdown{}
		dest := []any{&c.ID, &c.Name, &c.Provider, &c.SiteURL, &enabled, &configStatus, &c.Requests, &c.FailedRequests, &c.Error429, &c.Error5xx, &c.Timeouts, &c.AuthConfigErrors, &revenue, &cost, &p50ttft, &p95ttft, &p50lat, &p95lat, &c.AccountCount, &c.SchedulableAccountCount, &c.TempUnschedulableCount, &balance, &balanceAt, &balanceReason, &balanceThreshold, &openIncidents, &rateChangeAt, &oldRate, &newRate, &samples, &healthy, &c.Probe.LatestState, &c.Probe.LatestReason, &latestAt, &avgTTFT, &avgDuration, &confidence, &c.Probe.ConfidenceStatus, &financeRevenue}
		dest = append(dest, costBreakdownDestinations(costs)...)
		dest = append(dest, &coverage, &costs.ReportsEnabled)
		if err := rows.Scan(dest...); err != nil {
			return nil, err
		}
		costs.Finalize(financeRevenue)
		if coverage.Valid {
			costs.CoverageStartedAt = &coverage.Time
		}
		c.Costs = costs
		if costs.ReportsEnabled {
			revenue = sql.NullFloat64{Float64: financeRevenue, Valid: true}
			cost = sql.NullFloat64{Float64: costs.TotalCost, Valid: true}
		}
		c.Enabled, c.ConfigStatus = enabled, configStatus
		c.OpenIncidentCount = openIncidents
		c.BalanceUnavailableReason = balanceReason
		if balanceThreshold.Valid && balanceThreshold.Float64 > 0 {
			v := balanceThreshold.Float64
			c.BalanceThresholdCNY = &v
		}
		if balance.Valid {
			v := balance.Float64
			c.BalanceCNY = &v
			c.BalanceAvailable = balanceReason == ""
			if c.BalanceThresholdCNY == nil && c.BalanceAvailable {
				c.BalanceAvailable = false
				c.BalanceUnavailableReason = "threshold_not_configured"
			}
			c.BalanceLow = c.BalanceAvailable && c.BalanceThresholdCNY != nil && *c.BalanceCNY < *c.BalanceThresholdCNY
		} else if c.BalanceUnavailableReason == "" {
			c.BalanceUnavailableReason = "no_snapshot"
		}
		if balanceAt.Valid {
			t := balanceAt.Time
			c.BalanceObservedAt = &t
		}
		if rateChangeAt.Valid {
			t := rateChangeAt.Time
			c.LastRateChangeAt = &t
		}
		if oldRate.Valid {
			v := oldRate.Float64
			c.LastRateChangeOldMultiplier = &v
		}
		if newRate.Valid {
			v := newRate.Float64
			c.LastRateChangeNewMultiplier = &v
		}
		c.CompletedRequests = c.Requests
		if total := c.Requests + c.FailedRequests; total > 0 {
			rate := float64(c.Requests) / float64(total)
			c.SuccessRate = &rate
		}
		c.Probe.Samples, c.Probe.HealthySamples, c.Probe.ConfidenceSamples = samples, healthy, confidence
		if latestAt.Valid {
			t := latestAt.Time
			c.Probe.LatestObservedAt = &t
		}
		if revenue.Valid {
			v := revenue.Float64
			c.Revenue = &v
		}
		if cost.Valid {
			v := cost.Float64
			c.UpstreamCost = &v
		}
		if c.Revenue != nil && c.UpstreamCost != nil {
			businessCost := *c.UpstreamCost
			if costs.ReportsEnabled {
				businessCost = costs.BusinessCost
			}
			gp := *c.Revenue - businessCost
			c.EstimatedGrossProfit = &gp
			if *c.Revenue != 0 {
				r := gp / *c.Revenue
				c.EstimatedGrossProfitRate = &r
			}
		}
		assignPercentile := func(v sql.NullFloat64) *int64 {
			if !v.Valid {
				return nil
			}
			n := int64(v.Float64)
			return &n
		}
		c.P50TTFTMs, c.P95TTFTMs, c.P50LatencyMs, c.P95LatencyMs = assignPercentile(p50ttft), assignPercentile(p95ttft), assignPercentile(p50lat), assignPercentile(p95lat)
		if avgTTFT.Valid {
			v := avgTTFT.Float64
			c.Probe.AverageTTFTMs = &v
		}
		if avgDuration.Valid {
			v := avgDuration.Float64
			c.Probe.AverageDurationMs = &v
		}
		c.DataQuality = "sufficient"
		if c.Requests == 0 && c.Probe.Samples == 0 {
			c.DataQuality = "insufficient"
		}
		c.OverallStatus = "operational"
		if !enabled || strings.EqualFold(configStatus, "disabled") {
			c.OverallStatus = "disabled"
		} else if c.AccountCount > 0 && c.SchedulableAccountCount == 0 {
			c.OverallStatus = "critical"
		} else if (c.FailedRequests > 0 && (c.SuccessRate == nil || *c.SuccessRate < 0.95)) || c.Probe.LatestState == "degraded" || c.Probe.LatestState == "error" {
			c.OverallStatus = "degraded"
		} else if c.DataQuality == "insufficient" {
			c.OverallStatus = "data_insufficient"
		}
		result.Items = append(result.Items, c)
	}
	return result, rows.Err()
}

func (r *upstreamConfigRepository) GetUpstreamDashboardDetail(ctx context.Context, id int64, filter service.UpstreamDashboardFilter) (*service.UpstreamDashboardDetail, error) {
	now := filter.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	start, end, _ := dashboardWindow(filter.Window, now)
	detail := &service.UpstreamDashboardDetail{}
	detail.ID = id
	if filter.Section == "" {
		filter.ConfigID = id
		result, err := r.GetUpstreamDashboard(ctx, filter)
		if err != nil {
			return nil, err
		}
		if len(result.Items) == 0 {
			return nil, service.ErrUpstreamConfigNotFound
		}
		detail.UpstreamDashboardCard = result.Items[0]
		start, end = result.StartAt, result.EndAt
		if detail.Revenue == nil || detail.UpstreamCost == nil {
			detail.ProfitUnavailable = true
			detail.ProfitReason = "cost_or_currency_data_missing"
		}
	} else {
		var exists bool
		var coverage sql.NullTime
		costs := &usagestats.UpstreamCostBreakdown{}
		query := `SELECT EXISTS (SELECT 1 FROM upstream_configs WHERE id = $1 AND deleted_at IS NULL), ` + upstreamCostReportsEnabledSQL + `, ` + upstreamCostCoverageSQL
		if err := scanSingleRow(ctx, r.client, query, []any{id}, &exists, &costs.ReportsEnabled, &coverage); err != nil {
			return nil, err
		}
		if !exists {
			return nil, service.ErrUpstreamConfigNotFound
		}
		if coverage.Valid {
			costs.CoverageStartedAt = &coverage.Time
		}
		detail.Costs = costs
	}
	if filter.Section != service.UpstreamDashboardOperationsSection {
		if err := r.loadUpstreamDashboardTraffic(ctx, detail, start, end); err != nil {
			return nil, err
		}
	}
	if filter.Section != service.UpstreamDashboardTrafficSection {
		if err := r.loadUpstreamDashboardOperations(ctx, detail, start, end); err != nil {
			return nil, err
		}
	}
	return detail, nil
}

func (r *upstreamConfigRepository) loadUpstreamDashboardTraffic(ctx context.Context, detail *service.UpstreamDashboardDetail, start, end time.Time) error {
	trendQuery := `WITH ` + upstreamCostRowsForConfigWindow("$1", "$2", "$3") + `
      SELECT date_trunc('hour', occurred_at AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
        COUNT(DISTINCT request_id) FILTER (WHERE usage_row AND source = 'business'),
        COALESCE(SUM(revenue), 0), ` + upstreamCostBreakdownProjection + `
      FROM cost_rows GROUP BY 1 ORDER BY 1`
	if !detail.Costs.ReportsEnabled {
		trendQuery = `SELECT date_trunc('hour', ul.created_at), COUNT(DISTINCT ul.request_id),
          COALESCE(SUM(ul.actual_cost),0), COALESCE(SUM(` + dashboardUpstreamCostExpression + `),0),
          0, 0, 0, 0, 0
        FROM usage_logs ul WHERE ul.upstream_config_id = $3 AND ul.created_at >= $1 AND ul.created_at < $2
        GROUP BY 1 ORDER BY 1`
	}
	trendRows, err := r.client.QueryContext(ctx, trendQuery, start, end, detail.ID)
	if err != nil {
		return err
	}
	defer trendRows.Close()
	for trendRows.Next() {
		var point service.UpstreamDashboardTrendPoint
		var bucket time.Time
		costs := &usagestats.UpstreamCostBreakdown{
			ReportsEnabled: detail.Costs.ReportsEnabled, CoverageStartedAt: detail.Costs.CoverageStartedAt,
		}
		dest := append([]any{&bucket, &point.Requests, &point.Revenue}, costBreakdownDestinations(costs)...)
		if err := trendRows.Scan(dest...); err != nil {
			return err
		}
		costs.Finalize(point.Revenue)
		point.UpstreamCost = costs.TotalCost
		if costs.ReportsEnabled {
			point.Costs = costs
		}
		point.Bucket = bucket.UTC()
		detail.Trend = append(detail.Trend, point)
	}
	if err := trendRows.Err(); err != nil {
		return err
	}

	modelRows, err := r.client.QueryContext(ctx, `SELECT COALESCE(NULLIF(TRIM(ul.requested_model),''), NULLIF(TRIM(ul.model),''), '-') model, COUNT(DISTINCT ul.request_id)
      FROM usage_logs ul `+managedMonitorUsageJoin+` WHERE ul.upstream_config_id=$1 AND ul.created_at >= $2 AND ul.created_at < $3
        AND (NOT $4::boolean OR NOT (`+managedMonitorUsage+`))
      GROUP BY 1 ORDER BY 2 DESC LIMIT 20`, detail.ID, start, end, detail.Costs.ReportsEnabled)
	if err != nil {
		return err
	}
	defer modelRows.Close()
	for modelRows.Next() {
		var stat service.UpstreamDashboardModelStat
		if err := modelRows.Scan(&stat.Model, &stat.Requests); err != nil {
			return err
		}
		detail.Traffic.Models = append(detail.Traffic.Models, stat)
	}
	return modelRows.Err()
}

func (r *upstreamConfigRepository) loadUpstreamDashboardOperations(ctx context.Context, detail *service.UpstreamDashboardDetail, start, end time.Time) error {
	if err := r.loadRecentOperationalCosts(ctx, detail, start, end); err != nil {
		return err
	}

	errorRows, err := r.client.QueryContext(ctx, `SELECT created_at, COALESCE(NULLIF(TRIM(model),''),'-'),
      CASE WHEN COALESCE(upstream_status_code,status_code) = 429 THEN 'rate_limit'
           WHEN COALESCE(upstream_status_code,status_code) >= 500 THEN 'server'
           WHEN error_type ILIKE '%timeout%' OR network_error_type ILIKE '%timeout%' THEN 'timeout'
           WHEN error_type ILIKE '%auth%' OR error_type ILIKE '%config%' OR COALESCE(upstream_status_code,status_code) IN (401,403) THEN 'auth_config'
           ELSE 'other' END,
      COALESCE(upstream_status_code,status_code,0)
      FROM ops_error_logs WHERE account_id IN (SELECT id FROM accounts WHERE upstream_config_id=$1)
        AND created_at >= $2 AND created_at < $3
      ORDER BY created_at DESC, id DESC LIMIT 20`, detail.ID, start, end)
	if err != nil {
		return err
	}
	defer errorRows.Close()
	for errorRows.Next() {
		var e service.UpstreamDashboardError
		var at time.Time
		if err := errorRows.Scan(&at, &e.Model, &e.Category, &e.StatusCode); err != nil {
			return err
		}
		e.OccurredAt = at.UTC().Format(time.RFC3339)
		detail.Errors = append(detail.Errors, e)
	}
	if err := errorRows.Err(); err != nil {
		return err
	}

	incidentRows, err := r.client.QueryContext(ctx, `SELECT id, upstream_config_id, incident_type, severity, status, title, metric_value, threshold_value, details, first_seen_at, last_seen_at, resolved_at, occurrence_count
	  FROM upstream_incidents
	 WHERE upstream_config_id=$1 AND status NOT IN ('resolved','closed')
	 ORDER BY last_seen_at DESC, id DESC LIMIT 20`, detail.ID)
	if err != nil {
		return err
	}
	defer incidentRows.Close()
	for incidentRows.Next() {
		var incident service.UpstreamDashboardIncident
		var metric, threshold sql.NullFloat64
		var detailsRaw []byte
		var resolvedAt sql.NullTime
		if err := incidentRows.Scan(&incident.ID, &incident.ConfigID, &incident.Type, &incident.Severity, &incident.Status, &incident.Title, &metric, &threshold, &detailsRaw, &incident.OpenedAt, &incident.LastObservedAt, &resolvedAt, &incident.OccurrenceCount); err != nil {
			return err
		}
		if metric.Valid {
			value := metric.Float64
			incident.MetricValue = &value
		}
		if threshold.Valid {
			value := threshold.Float64
			incident.ThresholdValue = &value
		}
		if len(detailsRaw) > 0 {
			_ = json.Unmarshal(detailsRaw, &incident.Metadata)
		}
		if resolvedAt.Valid {
			value := resolvedAt.Time
			incident.ResolvedAt = &value
		}
		detail.RecentIncidents = append(detail.RecentIncidents, incident)
	}
	if err := incidentRows.Err(); err != nil {
		return err
	}

	rateRows, err := r.client.QueryContext(ctx, `SELECT event_type,
	    CASE WHEN jsonb_typeof(COALESCE(payload->'old_rate', payload->'old_effective_rate')) = 'number'
	         THEN (COALESCE(payload->>'old_rate', payload->>'old_effective_rate'))::double precision END,
	    CASE WHEN jsonb_typeof(COALESCE(payload->'new_rate', payload->'new_effective_rate')) = 'number'
	         THEN (COALESCE(payload->>'new_rate', payload->>'new_effective_rate'))::double precision END,
	    occurred_at
	  FROM upstream_events
	 WHERE upstream_config_id=$1
	   AND event_type IN ('recharge_rate_changed','key_rate_changed','key_effective_rate_changed','key_actual_rate_changed')
	   AND occurred_at <= $2
	 ORDER BY occurred_at DESC, id DESC LIMIT 20`, detail.ID, end)
	if err != nil {
		return err
	}
	defer rateRows.Close()
	for rateRows.Next() {
		var change service.UpstreamDashboardRateChange
		var oldRate, newRate sql.NullFloat64
		if err := rateRows.Scan(&change.Type, &oldRate, &newRate, &change.OccurredAt); err != nil {
			return err
		}
		if oldRate.Valid {
			value := oldRate.Float64
			change.OldRate = &value
		}
		if newRate.Valid {
			value := newRate.Float64
			change.NewRate = &value
		}
		detail.RecentRateChanges = append(detail.RecentRateChanges, change)
	}
	return rateRows.Err()
}

func (r *upstreamConfigRepository) loadRecentOperationalCosts(ctx context.Context, detail *service.UpstreamDashboardDetail, start, end time.Time) error {
	page, err := r.listUpstreamOperationalCosts(ctx, service.UpstreamOperationalCostFilter{ConfigID: detail.ID}, start, end)
	if err != nil {
		return err
	}
	detail.RecentOperationalCosts = page.Items
	return nil
}
