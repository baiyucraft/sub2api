package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestFinancialLedgersMigrationDefinesAppendOnlyLedgerSurfaces(t *testing.T) {
	content, err := FS.ReadFile("321_financial_ledgers.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	for _, marker := range []string{
		"CREATE TABLE IF NOT EXISTS cash_ledger",
		"CREATE TABLE IF NOT EXISTS subscription_ledger",
		"CREATE TABLE IF NOT EXISTS affiliate_ledger",
		"CREATE TABLE IF NOT EXISTS cost_ledger",
		"operation_id VARCHAR(128) NOT NULL UNIQUE",
		"reversal_of BIGINT",
		"status IN ('pending', 'posted', 'reversed')",
	} {
		require.Contains(t, sql, marker)
	}
}
