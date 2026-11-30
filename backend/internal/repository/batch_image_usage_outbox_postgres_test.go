//go:build distribution_postgres && !integration

package repository

import (
	"context"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestBatchImageSettlementUsageOutboxNativePostgres(t *testing.T) {
	db := newNativePostgresTestDatabase(t, "batch_image_usage_outbox")
	require.NoError(t, ApplyMigrations(context.Background(), db))
	testBatchImageSettlementUsageOutbox(t, db)
}
