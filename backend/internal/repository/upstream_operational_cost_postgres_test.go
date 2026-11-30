//go:build distribution_postgres && !integration

package repository

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/Wei-Shaw/sub2api/migrations"
	"github.com/stretchr/testify/require"
)

func TestUpstreamOperationalCostNativePostgresDeduplicatesConcurrentReplay(t *testing.T) {
	db := newNativePostgresTestDatabase(t, "operational_cost_attempt")
	ctx := context.Background()
	_, err := db.ExecContext(ctx, `CREATE TABLE usage_logs (id BIGINT PRIMARY KEY);
		CREATE TABLE batch_image_jobs (batch_id VARCHAR(64) PRIMARY KEY);`)
	require.NoError(t, err)
	migration, err := migrations.FS.ReadFile("314_upstream_operational_costs.sql")
	require.NoError(t, err)
	_, err = db.ExecContext(ctx, string(migration))
	require.NoError(t, err)
	repo := &operationalCostRepository{db: db}
	accountID, configID, keyID := int64(31), int64(42), int64(57)
	amount := .024
	entry := service.OperationalCostEntry{
		AttemptID: "probe-attempt", RoundID: "probe-round", OccurredAt: time.Now(),
		Source: service.OperationalCostSourceHealthProbe, Provider: service.PlatformOpenAI,
		AccountID: accountID, UpstreamConfigID: configID, UpstreamKeyID: keyID,
		Model: "gpt-5.1", Protocol: "responses", Status: "estimated", CostCNY: &amount,
		Usage: service.OperationalCostUsage{Tokens: service.UsageTokens{InputTokens: 200, OutputTokens: 50}, Complete: true, Requests: 1},
	}
	var writes sync.WaitGroup
	const replayCount = 8
	errors := make(chan error, replayCount)
	for range replayCount {
		writes.Go(func() { errors <- repo.InsertOperationalCost(ctx, entry) })
	}
	writes.Wait()
	close(errors)
	for err := range errors {
		require.NoError(t, err)
	}
	var count, tokens int
	var totalCost float64
	require.NoError(t, db.QueryRowContext(ctx, `
		SELECT COUNT(*), SUM(cost_cny), SUM((usage->'tokens'->>'InputTokens')::INTEGER)
		FROM upstream_operational_cost_entries WHERE attempt_id = $1 AND upstream_config_id = $2`, entry.AttemptID, configID).
		Scan(&count, &totalCost, &tokens))
	require.Equal(t, 1, count)
	require.InDelta(t, amount, totalCost, 1e-12)
	require.Equal(t, 200, tokens)
}
