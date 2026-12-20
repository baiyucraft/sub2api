package migrations

import (
	"strings"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestUsageExportMigrationDefinesDurableTaskSurface(t *testing.T) {
	content, err := FS.ReadFile("323_usage_export_tasks.sql")
	require.NoError(t, err)
	sql := strings.Join(strings.Fields(string(content)), " ")
	for _, marker := range []string{
		"CREATE TABLE IF NOT EXISTS usage_export_tasks",
		"filters JSONB NOT NULL",
		"lease_owner VARCHAR(128)",
		"expires_at TIMESTAMPTZ NOT NULL",
		"CONSTRAINT usage_export_tasks_format_check CHECK (format IN ('csv','xlsx'))",
		"CONSTRAINT usage_export_tasks_status_check CHECK (status IN ('pending','running','completed','failed','canceled','expired'))",
		"idx_usage_export_tasks_claim",
	} {
		require.Contains(t, sql, marker)
	}
}
