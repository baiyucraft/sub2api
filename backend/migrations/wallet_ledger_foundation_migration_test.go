package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestWalletLedgerFoundationMigration(t *testing.T) {
	content, err := FS.ReadFile("320_wallet_ledger_foundation.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	for _, marker := range []string{
		"CREATE TABLE IF NOT EXISTS wallet_ledger_opening_balances",
		"INSERT INTO wallet_ledger_opening_balances (user_id, balance)",
		"CREATE TABLE IF NOT EXISTS wallet_ledger",
		"operation_id VARCHAR(128) NOT NULL",
		"CONSTRAINT wallet_ledger_operation_uq UNIQUE (operation_id)",
		"CONSTRAINT wallet_ledger_direction_ck CHECK (direction IN ('credit', 'debit'))",
		"CONSTRAINT wallet_ledger_status_ck CHECK (status IN ('pending', 'posted', 'reversed'))",
		"wallet_ledger_user_effective_idx",
		"wallet_ledger_source_idx",
	} {
		require.Contains(t, sql, marker)
	}
}
