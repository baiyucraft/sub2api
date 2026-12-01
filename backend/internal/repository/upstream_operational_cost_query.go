package repository

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

func (r *upstreamConfigRepository) ListUpstreamOperationalCosts(ctx context.Context, filter service.UpstreamOperationalCostFilter) (*service.UpstreamOperationalCostPage, error) {
	start, end, window := dashboardWindow(filter.Window, filter.Now)
	page, err := r.listUpstreamOperationalCosts(ctx, filter, start, end)
	if err != nil {
		return nil, err
	}
	page.Window = window
	return page, nil
}

func (r *upstreamConfigRepository) listUpstreamOperationalCosts(ctx context.Context, filter service.UpstreamOperationalCostFilter, start, end time.Time) (*service.UpstreamOperationalCostPage, error) {
	limit := filter.Limit
	if limit <= 0 {
		limit = 50
	}
	limit = min(limit, 100)
	args := []any{start, end}
	where := []string{"occurred_at >= $1", "occurred_at < $2"}
	addFilter := func(column string, value any) {
		args = append(args, value)
		where = append(where, fmt.Sprintf("%s = $%d", column, len(args)))
	}
	if filter.ConfigID > 0 {
		addFilter("upstream_config_id", filter.ConfigID)
	}
	if filter.AccountID > 0 {
		addFilter("account_id", filter.AccountID)
	}
	if filter.Source != "" {
		addFilter("source", filter.Source)
	}
	if filter.Status != "" {
		addFilter("report_status", filter.Status)
	}
	if filter.Before != nil {
		args = append(args, filter.Before.OccurredAt, filter.Before.AttemptID)
		where = append(where, fmt.Sprintf("(occurred_at, attempt_id) < ($%d, $%d)", len(args)-1, len(args)))
	}
	args = append(args, limit+1)
	query := fmt.Sprintf(`SELECT attempt_id, round_id, occurred_at, source, account_id, upstream_config_id,
		upstream_key_id, monitor_id, group_id, provider, model, protocol, usage, report_status, reason,
		CASE WHEN report_status = 'quota_only' THEN NULL ELSE COALESCE(usd_cost, 0) END,
		base_cost, account_rate_multiplier, currency, to_cny_rate, http_status, request_id
		FROM (
			SELECT projected.*, CASE
				WHEN status = 'quota_only' THEN status
				WHEN usd_cost IS NULL THEN 'no_charge'
				WHEN status <> 'unknown' THEN status
				WHEN reason = 'missing_conversion' AND usage->'pricing' IS NULL THEN 'billed'
				ELSE 'estimated' END AS report_status
			FROM (SELECT oc.*, `+operationalLedgerCostSQL+` AS usd_cost
				FROM upstream_operational_cost_entries oc
				WHERE occurred_at >= $1 AND occurred_at < $2
				  AND NOT (`+localMonitorLedger+` AND EXISTS (SELECT 1 FROM usage_logs ul WHERE ul.request_id = oc.request_id))
			) projected
		) costs WHERE %s
		ORDER BY occurred_at DESC, attempt_id DESC LIMIT $%d`, strings.Join(where, " AND "), len(args))
	rows, err := r.client.QueryContext(ctx, query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	page := &service.UpstreamOperationalCostPage{
		StartAt: start, EndAt: end,
		Items: make([]service.UpstreamOperationalCostDetail, 0, limit),
	}
	for rows.Next() {
		if len(page.Items) == limit {
			last := page.Items[limit-1]
			page.NextCursor = &service.UpstreamOperationalCostCursor{OccurredAt: last.OccurredAt, AttemptID: last.AttemptID}
			break
		}
		var row service.UpstreamOperationalCostDetail
		var usage []byte
		if err := rows.Scan(&row.AttemptID, &row.RoundID, &row.OccurredAt, &row.Source, &row.AccountID,
			&row.UpstreamConfigID, &row.UpstreamKeyID, &row.MonitorID, &row.GroupID, &row.Provider, &row.Model,
			&row.Protocol, &usage, &row.Status, &row.Reason, &row.CostCNY, &row.BaseCost,
			&row.AccountRateMultiplier, &row.Currency, &row.ToCNYRate, &row.HTTPStatus, &row.RequestID); err != nil {
			return nil, err
		}
		if err := json.Unmarshal(usage, &row.Usage); err != nil {
			return nil, fmt.Errorf("decode operational cost usage: %w", err)
		}
		page.Items = append(page.Items, row)
	}
	return page, rows.Err()
}
