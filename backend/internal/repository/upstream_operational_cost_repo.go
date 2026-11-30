package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

type operationalCostRepository struct {
	db *sql.DB
}

func ProvideHTTPUpstream(cfg *config.Config, db *sql.DB, billing *service.BillingService) service.HTTPUpstream {
	dataDir := strings.TrimSpace(os.Getenv("DATA_DIR"))
	if dataDir == "" {
		dataDir = cfg.Pricing.DataDir
	}
	service.InitOperationalCostRecorder(&operationalCostRepository{db: db}, billing, filepath.Join(dataDir, "upstream-operational-cost-pending"))
	return NewHTTPUpstream(cfg)
}

func (r *operationalCostRepository) InsertOperationalCost(ctx context.Context, e service.OperationalCostEntry) error {
	usage, err := json.Marshal(e.Usage)
	if err != nil {
		return err
	}
	_, err = r.db.ExecContext(ctx, `
		INSERT INTO upstream_operational_cost_entries (
			attempt_id, round_id, occurred_at, source, account_id, upstream_config_id,
			upstream_key_id, monitor_id, group_id, provider, model, protocol, usage,
			status, reason, cost_cny, base_cost, account_rate_multiplier, currency,
			to_cny_rate, http_status, request_id
		) VALUES (
			$1, $2, $3, $4, NULLIF($5::bigint,0), NULLIF($6::bigint,0),
			NULLIF($7::bigint,0), NULLIF($8::bigint,0), NULLIF($9::bigint,0), $10, $11, $12, $13::jsonb,
			$14, $15, $16, $17, $18, $19, $20, NULLIF($21::integer,0), $22
		) ON CONFLICT (attempt_id) DO NOTHING`,
		e.AttemptID, e.RoundID, e.OccurredAt, e.Source, e.AccountID, e.UpstreamConfigID,
		e.UpstreamKeyID, e.MonitorID, e.GroupID, e.Provider, e.Model, e.Protocol, string(usage),
		e.Status, e.Reason, e.CostCNY, e.BaseCost, e.AccountRateMultiplier, e.Currency,
		e.ToCNYRate, e.HTTPStatus, e.RequestID)
	return err
}
