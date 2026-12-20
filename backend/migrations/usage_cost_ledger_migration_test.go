package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestUsageCostLedgerMigrationDefinesTransactionalDualWriteAndReconciliation(t *testing.T) {
	content, err := FS.ReadFile("325_usage_cost_ledger.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	for _, marker := range []string{
		"CREATE TABLE IF NOT EXISTS usage_cost_ledger_revisions",
		"CREATE OR REPLACE FUNCTION sub2api_usage_account_cost",
		"CREATE OR REPLACE FUNCTION sub2api_record_usage_cost_ledger",
		"AFTER INSERT OR UPDATE OF account_stats_cost, total_cost, account_rate_multiplier",
		"usage_logs_cost_ledger_dual_write",
		"reversal_of",
		"revision = usage_cost_ledger_revisions.revision + 1",
		"usage-log:%s:revision:%s:reversal",
		"usage-log:%s:revision:%s:posting",
		"ON CONFLICT (operation_id) DO NOTHING",
		"CREATE OR REPLACE FUNCTION reconcile_usage_cost_ledger",
		"ABS(COALESCE(ledger_daily.ledger_total, 0) - COALESCE(usage_daily.usage_total, 0)) <= 0.00000001",
	} {
		require.Contains(t, sql, marker)
	}
}
