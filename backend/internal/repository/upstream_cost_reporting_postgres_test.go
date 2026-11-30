//go:build distribution_postgres && !integration

package repository

import (
	"context"
	"testing"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	_ "github.com/Wei-Shaw/sub2api/ent/runtime"
	"github.com/stretchr/testify/require"
)

func TestUpstreamCostReportingNativePostgres(t *testing.T) {
	db := newNativePostgresTestDatabase(t, "operational_cost_reporting")
	require.NoError(t, ApplyMigrations(context.Background(), db))
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	tx, err := client.Tx(context.Background())
	require.NoError(t, err)
	t.Cleanup(func() { require.NoError(t, tx.Rollback()) })
	testUpstreamCostReportingProbeAndBusinessAttribution(t, tx)
}
