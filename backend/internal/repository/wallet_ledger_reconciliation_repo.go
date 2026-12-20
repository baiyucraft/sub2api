package repository

import (
	"context"
	"database/sql"
	"fmt"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

type walletLedgerReconciliationRepository struct {
	db *sql.DB
}

func NewWalletLedgerReconciliationRepository(_ *dbent.Client, sqlDB *sql.DB) service.WalletLedgerReconciliationRepository {
	return &walletLedgerReconciliationRepository{db: sqlDB}
}

func (r *walletLedgerReconciliationRepository) ListMismatches(ctx context.Context, tolerance float64, limit int) ([]service.WalletLedgerReconciliationEntry, error) {
	if r == nil || r.db == nil {
		return nil, fmt.Errorf("wallet ledger reconciliation database is nil")
	}
	const query = `
WITH posted AS (
    SELECT user_id,
           COUNT(*)::bigint AS ledger_entry_count,
           COALESCE(SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END), 0)::double precision AS net_delta
    FROM wallet_ledger
    WHERE status = 'posted'
    GROUP BY user_id
), calculated AS (
    SELECT u.id AS user_id,
           o.balance::double precision AS opening_balance,
           (o.balance + COALESCE(p.net_delta, 0))::double precision AS expected_balance,
           u.balance::double precision AS actual_balance,
           COALESCE(p.ledger_entry_count, 0)::bigint AS ledger_entry_count
    FROM users u
    JOIN wallet_ledger_opening_balances o ON o.user_id = u.id
    LEFT JOIN posted p ON p.user_id = u.id
    WHERE u.deleted_at IS NULL
)
SELECT user_id, opening_balance, expected_balance, actual_balance,
       (actual_balance - expected_balance)::double precision AS difference,
       ledger_entry_count
FROM calculated
WHERE ABS(actual_balance - expected_balance) > $1
ORDER BY ABS(actual_balance - expected_balance) DESC, user_id
LIMIT $2`
	rows, err := r.db.QueryContext(ctx, query, tolerance, limit)
	if err != nil {
		return nil, fmt.Errorf("list wallet ledger mismatches: %w", err)
	}
	defer rows.Close()

	result := make([]service.WalletLedgerReconciliationEntry, 0)
	for rows.Next() {
		var entry service.WalletLedgerReconciliationEntry
		if err := rows.Scan(
			&entry.UserID,
			&entry.OpeningBalance,
			&entry.ExpectedBalance,
			&entry.ActualBalance,
			&entry.Difference,
			&entry.LedgerEntryCount,
		); err != nil {
			return nil, fmt.Errorf("scan wallet ledger mismatch: %w", err)
		}
		result = append(result, entry)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("iterate wallet ledger mismatches: %w", err)
	}
	return result, nil
}
