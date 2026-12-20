package migrations

import (
	"strings"
	"testing"
)

func TestRefundReceivablesMigrationDefinesIdempotentReceivableSurface(t *testing.T) {
	content, err := FS.ReadFile("326_refund_receivables.sql")
	if err != nil {
		t.Fatal(err)
	}
	sql := strings.ToLower(string(content))
	for _, fragment := range []string{
		"create table if not exists refund_receivables",
		"operation_id varchar(128) not null unique",
		"receivable_amount numeric(20, 8) not null",
		"status in ('open', 'settled', 'cancelled')",
	} {
		if !strings.Contains(sql, fragment) {
			t.Fatalf("migration missing %q", fragment)
		}
	}
}
