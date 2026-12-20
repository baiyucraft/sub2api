package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestAdminBalanceAdjustmentsMigrationDefinesKindsAndUniqueGiftLink(t *testing.T) {
	content, err := FS.ReadFile("322_admin_balance_adjustments.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	require.Contains(t, sql, "ADD COLUMN IF NOT EXISTS adjustment_kind")
	require.Contains(t, sql, "adjustment_kind IS NULL OR adjustment_kind IN ('recharge', 'gift', 'adjustment')")
	require.Contains(t, sql, "redeem_code_id BIGINT REFERENCES redeem_codes(id) ON DELETE RESTRICT")
	require.Contains(t, sql, "extra_cost_entries_redeem_code_uq")
	require.Contains(t, sql, "WHERE redeem_code_id IS NOT NULL")
	require.Contains(t, sql, "extra_cost_entries_redeem_code_idx")
	require.NotContains(t, strings.ToUpper(sql), "UPDATE REDEEM_CODES")
}
