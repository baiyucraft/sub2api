package migrations

import (
	"strings"
	"testing"
)

func TestAdaptiveSchedulingMigration(t *testing.T) {
	sql, err := FS.ReadFile("327_adaptive_scheduling.sql")
	if err != nil {
		t.Fatal(err)
	}
	for _, part := range []string{"INSERT INTO settings", "ON CONFLICT (key) DO NOTHING", `"low_rate_first":false`, `"adaptive_concurrency":false`, `"account_breaker":true`} {
		if !strings.Contains(string(sql), part) {
			t.Fatalf("missing %s", part)
		}
	}
}
