package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

type walletLedgerWriter struct {
	client *dbent.Client
}

func NewWalletLedgerWriter(client *dbent.Client) service.FinancialLedgerWriter {
	return &walletLedgerWriter{client: client}
}

func (w *walletLedgerWriter) Write(ctx context.Context, entry service.WalletLedgerEntry) error {
	if w == nil || w.client == nil {
		return errors.New("wallet ledger client is nil")
	}
	client := w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		client = tx.Client()
	}
	return writeWalletLedgerSQL(ctx, client, entry)
}

func (w *walletLedgerWriter) WriteSQL(ctx context.Context, tx *sql.Tx, entry service.WalletLedgerEntry) error {
	if w == nil || tx == nil {
		return errors.New("wallet ledger transaction is nil")
	}
	return writeWalletLedgerSQL(ctx, tx, entry)
}

func (w *walletLedgerWriter) WriteCost(ctx context.Context, entry service.CostLedgerEntry) error {
	if w == nil || w.client == nil {
		return errors.New("cost ledger client is nil")
	}
	exec := walletLedgerExec(w.client)
	if tx := dbent.TxFromContext(ctx); tx != nil {
		exec = tx.Client()
	}
	return writeCostLedgerSQL(ctx, exec, entry)
}

func (w *walletLedgerWriter) WriteCostSQL(ctx context.Context, tx *sql.Tx, entry service.CostLedgerEntry) error {
	if w == nil || tx == nil {
		return errors.New("cost ledger transaction is nil")
	}
	return writeCostLedgerSQL(ctx, tx, entry)
}

func (w *walletLedgerWriter) WriteCostReversals(ctx context.Context, sourceType string, sourceID int64, operationID string, effectiveAt time.Time) error {
	if w == nil || w.client == nil {
		return errors.New("cost ledger client is nil")
	}
	var exec walletLedgerExec = w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		exec = tx.Client()
	}
	_, err := exec.ExecContext(ctx, `
INSERT INTO cost_ledger
    (user_id, category, amount, source_type, source_id, operation_id, status, effective_at, metadata, reversal_of)
SELECT user_id, category, -amount, 'payment_refund', $2,
       $3 || ':cost:' || id::text, 'posted', $4,
       jsonb_build_object('reversal_of', id, 'refund_operation_id', $3), id
FROM cost_ledger
WHERE source_type = $1 AND source_id = $2 AND status = 'posted' AND reversal_of IS NULL
ON CONFLICT (operation_id) DO NOTHING`, sourceType, sourceID, operationID, effectiveAt)
	if err != nil {
		return fmt.Errorf("write cost ledger reversals: %w", err)
	}
	return nil
}

func (w *walletLedgerWriter) WriteCashLedger(ctx context.Context, entry service.CashLedgerEntry) error {
	if w == nil || w.client == nil {
		return errors.New("cash ledger client is nil")
	}
	var exec walletLedgerExec = w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		exec = tx.Client()
	}
	return writeCashLedgerSQL(ctx, exec, entry)
}

func (w *walletLedgerWriter) WriteSubscriptionLedger(ctx context.Context, entry service.SubscriptionLedgerEntry) error {
	if w == nil || w.client == nil {
		return errors.New("subscription ledger client is nil")
	}
	var exec walletLedgerExec = w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		exec = tx.Client()
	}
	return writeSubscriptionLedgerSQL(ctx, exec, entry)
}

func (w *walletLedgerWriter) WriteAffiliateLedger(ctx context.Context, entry service.AffiliateLedgerEntry) error {
	if w == nil || w.client == nil {
		return errors.New("affiliate ledger client is nil")
	}
	var exec walletLedgerExec = w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		exec = tx.Client()
	}
	return writeAffiliateLedgerSQL(ctx, exec, entry)
}

type walletLedgerExec interface {
	ExecContext(context.Context, string, ...any) (sql.Result, error)
}

func writeWalletLedgerSQL(ctx context.Context, exec walletLedgerExec, entry service.WalletLedgerEntry) error {
	const insert = `
INSERT INTO wallet_ledger
    (user_id, event_kind, direction, amount, effective_at, source_type, source_id,
     operation_id, actor_type, actor_id, reason, balance_before, balance_after)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NULLIF($9, ''), $10, $11, $12, $13)
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE wallet_ledger.user_id IS NOT DISTINCT FROM EXCLUDED.user_id
  AND wallet_ledger.event_kind IS NOT DISTINCT FROM EXCLUDED.event_kind
  AND wallet_ledger.direction IS NOT DISTINCT FROM EXCLUDED.direction
  AND wallet_ledger.amount IS NOT DISTINCT FROM EXCLUDED.amount
  AND wallet_ledger.effective_at IS NOT DISTINCT FROM EXCLUDED.effective_at
  AND wallet_ledger.source_type IS NOT DISTINCT FROM EXCLUDED.source_type
  AND wallet_ledger.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
  AND wallet_ledger.actor_type IS NOT DISTINCT FROM EXCLUDED.actor_type
  AND wallet_ledger.actor_id IS NOT DISTINCT FROM EXCLUDED.actor_id
  AND wallet_ledger.reason IS NOT DISTINCT FROM EXCLUDED.reason
  AND wallet_ledger.balance_before IS NOT DISTINCT FROM EXCLUDED.balance_before
  AND wallet_ledger.balance_after IS NOT DISTINCT FROM EXCLUDED.balance_after`
	result, err := exec.ExecContext(ctx, insert,
		entry.UserID, entry.EventKind, entry.Direction, entry.Amount,
		entry.EffectiveAt, entry.SourceType, entry.SourceID, entry.OperationID,
		entry.ActorType, entry.ActorID, walletLedgerReason(entry.Reason), entry.BalanceBefore, entry.BalanceAfter,
	)
	if err != nil {
		return fmt.Errorf("write wallet ledger: %w", err)
	}
	affected, err := result.RowsAffected()
	if err != nil {
		return fmt.Errorf("inspect wallet ledger write result: %w", err)
	}
	if affected == 0 {
		return fmt.Errorf("wallet ledger operation id conflict: %s", entry.OperationID)
	}
	return nil
}

// walletLedgerReason bounds the projection to the ledger column's character limit.
func walletLedgerReason(reason string) string {
	const maxChars = 500
	n := 0
	for offset := range reason {
		if n == maxChars {
			return reason[:offset]
		}
		n++
	}
	return reason
}

func writeCostLedgerSQL(ctx context.Context, exec walletLedgerExec, entry service.CostLedgerEntry) error {
	const insert = `
INSERT INTO cost_ledger
    (user_id, category, amount, source_type, source_id, operation_id, status, effective_at, metadata, reversal_of)
VALUES ($1, $2, $3, $4, $5, $6, 'posted', $7, '{}'::jsonb, $8)
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE cost_ledger.user_id IS NOT DISTINCT FROM EXCLUDED.user_id
  AND cost_ledger.category IS NOT DISTINCT FROM EXCLUDED.category
  AND cost_ledger.amount IS NOT DISTINCT FROM EXCLUDED.amount
  AND cost_ledger.source_type IS NOT DISTINCT FROM EXCLUDED.source_type
  AND cost_ledger.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
  AND cost_ledger.status IS NOT DISTINCT FROM EXCLUDED.status
  AND cost_ledger.reversal_of IS NOT DISTINCT FROM EXCLUDED.reversal_of`
	result, err := exec.ExecContext(ctx, insert,
		entry.UserID, entry.Category, entry.Amount, entry.SourceType, entry.SourceID,
		entry.OperationID, entry.EffectiveAt, entry.ReversalOf,
	)
	if err != nil {
		return fmt.Errorf("write cost ledger: %w", err)
	}
	affected, err := result.RowsAffected()
	if err != nil {
		return fmt.Errorf("inspect cost ledger write result: %w", err)
	}
	if affected == 0 {
		return fmt.Errorf("cost ledger operation id conflict: %s", entry.OperationID)
	}
	return nil
}

func writeCashLedgerSQL(ctx context.Context, exec walletLedgerExec, entry service.CashLedgerEntry) error {
	const insert = `
INSERT INTO cash_ledger
    (order_id, event_kind, pay_amount, credited_amount, refund_amount, currency,
     status, operation_id, effective_at, metadata)
VALUES ($1, $2, $3, $4, $5, COALESCE(NULLIF($6, ''), 'CNY'), 'posted', $7, $8,
        COALESCE(NULLIF($9, '')::jsonb, '{}'::jsonb))
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE cash_ledger.order_id IS NOT DISTINCT FROM EXCLUDED.order_id
  AND cash_ledger.event_kind IS NOT DISTINCT FROM EXCLUDED.event_kind
  AND cash_ledger.pay_amount IS NOT DISTINCT FROM EXCLUDED.pay_amount
  AND cash_ledger.credited_amount IS NOT DISTINCT FROM EXCLUDED.credited_amount
  AND cash_ledger.refund_amount IS NOT DISTINCT FROM EXCLUDED.refund_amount
  AND cash_ledger.currency IS NOT DISTINCT FROM EXCLUDED.currency
  AND cash_ledger.status IS NOT DISTINCT FROM EXCLUDED.status
  AND cash_ledger.effective_at IS NOT DISTINCT FROM EXCLUDED.effective_at
  AND cash_ledger.metadata IS NOT DISTINCT FROM EXCLUDED.metadata`
	result, err := exec.ExecContext(ctx, insert, entry.OrderID, entry.EventKind,
		entry.PayAmount, entry.CreditedAmount, entry.RefundAmount, entry.Currency,
		entry.OperationID, entry.EffectiveAt, entry.MetadataJSON)
	if err != nil {
		return fmt.Errorf("write cash ledger: %w", err)
	}
	affected, err := result.RowsAffected()
	if err != nil {
		return fmt.Errorf("inspect cash ledger write result: %w", err)
	}
	if affected == 0 {
		return fmt.Errorf("cash ledger operation id conflict: %s", entry.OperationID)
	}
	return nil
}

func writeSubscriptionLedgerSQL(ctx context.Context, exec walletLedgerExec, entry service.SubscriptionLedgerEntry) error {
	const insert = `
INSERT INTO subscription_ledger
    (user_id, subscription_id, event_kind, quantity, source_type, source_id,
     operation_id, status, effective_at, metadata)
VALUES ($1, $2, $3, $4, $5, $6, $7, 'posted', $8,
        COALESCE(NULLIF($9, '')::jsonb, '{}'::jsonb))
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE subscription_ledger.user_id IS NOT DISTINCT FROM EXCLUDED.user_id
  AND subscription_ledger.subscription_id IS NOT DISTINCT FROM EXCLUDED.subscription_id
  AND subscription_ledger.event_kind IS NOT DISTINCT FROM EXCLUDED.event_kind
  AND subscription_ledger.quantity IS NOT DISTINCT FROM EXCLUDED.quantity
  AND subscription_ledger.source_type IS NOT DISTINCT FROM EXCLUDED.source_type
  AND subscription_ledger.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
  AND subscription_ledger.status IS NOT DISTINCT FROM EXCLUDED.status
  AND subscription_ledger.effective_at IS NOT DISTINCT FROM EXCLUDED.effective_at
  AND subscription_ledger.metadata IS NOT DISTINCT FROM EXCLUDED.metadata`
	result, err := exec.ExecContext(ctx, insert, entry.UserID, entry.SubscriptionID,
		entry.EventKind, entry.Quantity, entry.SourceType, entry.SourceID,
		entry.OperationID, entry.EffectiveAt, entry.MetadataJSON)
	if err != nil {
		return fmt.Errorf("write subscription ledger: %w", err)
	}
	affected, err := result.RowsAffected()
	if err != nil {
		return fmt.Errorf("inspect subscription ledger write result: %w", err)
	}
	if affected == 0 {
		return fmt.Errorf("subscription ledger operation id conflict: %s", entry.OperationID)
	}
	return nil
}

func writeAffiliateLedgerSQL(ctx context.Context, exec walletLedgerExec, entry service.AffiliateLedgerEntry) error {
	const insert = `
INSERT INTO affiliate_ledger
    (user_id, event_kind, direction, amount, source_id, operation_id,
     status, effective_at, metadata)
VALUES ($1, $2, $3, $4, $5, $6, 'posted', $7,
        COALESCE(NULLIF($8, '')::jsonb, '{}'::jsonb))
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE affiliate_ledger.user_id IS NOT DISTINCT FROM EXCLUDED.user_id
  AND affiliate_ledger.event_kind IS NOT DISTINCT FROM EXCLUDED.event_kind
  AND affiliate_ledger.direction IS NOT DISTINCT FROM EXCLUDED.direction
  AND affiliate_ledger.amount IS NOT DISTINCT FROM EXCLUDED.amount
  AND affiliate_ledger.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
  AND affiliate_ledger.status IS NOT DISTINCT FROM EXCLUDED.status
  AND affiliate_ledger.effective_at IS NOT DISTINCT FROM EXCLUDED.effective_at
  AND affiliate_ledger.metadata IS NOT DISTINCT FROM EXCLUDED.metadata`
	result, err := exec.ExecContext(ctx, insert, entry.UserID, entry.EventKind,
		entry.Direction, entry.Amount, entry.SourceID, entry.OperationID,
		entry.EffectiveAt, entry.MetadataJSON)
	if err != nil {
		return fmt.Errorf("write affiliate ledger: %w", err)
	}
	affected, err := result.RowsAffected()
	if err != nil {
		return fmt.Errorf("inspect affiliate ledger write result: %w", err)
	}
	if affected == 0 {
		return fmt.Errorf("affiliate ledger operation id conflict: %s", entry.OperationID)
	}
	return nil
}

func (w *walletLedgerWriter) EnsureOpeningBalance(ctx context.Context, userID int64, balance float64) error {
	if w == nil || w.client == nil {
		return errors.New("wallet ledger client is nil")
	}
	client := w.client
	if tx := dbent.TxFromContext(ctx); tx != nil {
		client = tx.Client()
	}
	_, err := client.ExecContext(ctx, `
INSERT INTO wallet_ledger_opening_balances (user_id, balance, source, rule_version)
VALUES ($1, $2, 'signup', 'wallet-ledger-opening-v1')
ON CONFLICT (user_id) DO NOTHING`, userID, balance)
	if err != nil {
		return fmt.Errorf("write wallet ledger opening balance: %w", err)
	}
	return nil
}

var _ service.WalletLedgerWriter = (*walletLedgerWriter)(nil)
var _ service.WalletLedgerOpeningWriter = (*walletLedgerWriter)(nil)
var _ service.CostLedgerWriter = (*walletLedgerWriter)(nil)
var _ service.CostLedgerSQLWriter = (*walletLedgerWriter)(nil)
var _ service.CostLedgerReversalWriter = (*walletLedgerWriter)(nil)
var _ service.CashLedgerWriter = (*walletLedgerWriter)(nil)
var _ service.SubscriptionLedgerWriter = (*walletLedgerWriter)(nil)
var _ service.AffiliateLedgerWriter = (*walletLedgerWriter)(nil)
var _ service.FinancialLedgerWriter = (*walletLedgerWriter)(nil)
