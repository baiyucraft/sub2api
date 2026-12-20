package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestUsageBillingSettlementsMigrationDefinesDurableIdempotentQueue(t *testing.T) {
	content, err := FS.ReadFile("324_usage_billing_settlements.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	for _, marker := range []string{
		"CREATE TABLE IF NOT EXISTS usage_billing_settlements",
		"request_fingerprint VARCHAR(64) NOT NULL",
		"operation_id VARCHAR(160) NOT NULL",
		"command JSONB NOT NULL",
		"CONSTRAINT usage_billing_settlements_request_uq UNIQUE (request_id, api_key_id)",
		"CONSTRAINT usage_billing_settlements_operation_uq UNIQUE (operation_id)",
		"CONSTRAINT usage_billing_settlements_status_ck CHECK (status IN ('pending', 'processing', 'applied', 'failed'))",
		"usage_billing_settlements_ready_idx",
	} {
		require.Contains(t, sql, marker)
	}
}
