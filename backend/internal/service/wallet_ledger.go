package service

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"fmt"
	"strings"
	"time"
)

const walletLedgerOperationIDMaxLength = 128

// LedgerOperationID builds a deterministic, collision-resistant operation id
// from a namespace and scoped fields. The database columns are limited to 128
// characters, so long caller-provided idempotency keys are represented by a
// stable digest instead of being truncated into an ambiguous id.
func LedgerOperationID(namespace string, fields ...string) string {
	var b strings.Builder
	b.WriteString(strings.TrimSpace(namespace))
	for _, field := range fields {
		field = strings.TrimSpace(field)
		fmt.Fprintf(&b, "|%d:%s", len(field), field)
	}
	raw := b.String()
	if len(raw) <= walletLedgerOperationIDMaxLength {
		return raw
	}
	sum := sha256.Sum256([]byte(raw))
	return "ledger-v1:" + hex.EncodeToString(sum[:])
}

// WalletLedgerEntry is the immutable accounting event written during the
// transaction that changes a user's wallet balance.
type WalletLedgerEntry struct {
	UserID        int64
	EventKind     string
	Direction     string
	Amount        float64
	EffectiveAt   time.Time
	SourceType    string
	SourceID      *int64
	OperationID   string
	ActorType     string
	ActorID       *int64
	Reason        string
	BalanceBefore float64
	BalanceAfter  float64
}

// WalletLedgerWriter is optional during the staged rollout. When configured,
// the writer must use the transaction carried by ctx and fail the balance
// operation if the ledger write cannot be committed.
type WalletLedgerWriter interface {
	Write(ctx context.Context, entry WalletLedgerEntry) error
}

// WalletLedgerSQLWriter participates in database/sql transactions.
type WalletLedgerSQLWriter interface {
	WalletLedgerWriter
	WriteSQL(ctx context.Context, tx *sql.Tx, entry WalletLedgerEntry) error
}

// CostLedgerEntry is the append-only cost projection used during the staged
// financial-ledger rollout. Sources continue writing their legacy cost rows,
// then dual-write this projection in the same transaction when the configured
// wallet writer supports it.
type CostLedgerEntry struct {
	UserID      *int64
	Category    string
	Amount      float64
	SourceType  string
	SourceID    *int64
	OperationID string
	EffectiveAt time.Time
	ReversalOf  *int64
}

// CostLedgerWriter is optional to keep older tests and callers source
// compatible while the new ledger table is rolled out.
type CostLedgerWriter interface {
	WriteCost(ctx context.Context, entry CostLedgerEntry) error
}

// CostLedgerReversalWriter appends reversals for all posted costs attached to
// one source. Implementations must make the operation deterministic so a
// refund retry cannot duplicate a reversal.
type CostLedgerReversalWriter interface {
	WriteCostReversals(ctx context.Context, sourceType string, sourceID int64, operationID string, effectiveAt time.Time) error
}

// CostLedgerSQLWriter participates in database/sql transactions.
type CostLedgerSQLWriter interface {
	CostLedgerWriter
	WriteCostSQL(ctx context.Context, tx *sql.Tx, entry CostLedgerEntry) error
}

// CashLedgerEntry records the settled external payment projection. It is
// written alongside fulfillment while legacy payment_orders remains the
// source-compatible read model.
type CashLedgerEntry struct {
	OrderID        *int64
	EventKind      string
	PayAmount      float64
	CreditedAmount float64
	RefundAmount   float64
	Currency       string
	OperationID    string
	EffectiveAt    time.Time
	MetadataJSON   string
}

type CashLedgerWriter interface {
	WriteCashLedger(ctx context.Context, entry CashLedgerEntry) error
}

type SubscriptionLedgerEntry struct {
	UserID         int64
	SubscriptionID *int64
	EventKind      string
	Quantity       float64
	SourceType     string
	SourceID       *int64
	OperationID    string
	EffectiveAt    time.Time
	MetadataJSON   string
}

type SubscriptionLedgerWriter interface {
	WriteSubscriptionLedger(ctx context.Context, entry SubscriptionLedgerEntry) error
}

type AffiliateLedgerEntry struct {
	UserID       int64
	EventKind    string
	Direction    string
	Amount       float64
	SourceID     *int64
	OperationID  string
	EffectiveAt  time.Time
	MetadataJSON string
}

type AffiliateLedgerWriter interface {
	WriteAffiliateLedger(ctx context.Context, entry AffiliateLedgerEntry) error
}

// FinancialLedgerWriter groups the optional stage-3 projections. Keeping the
// individual interfaces separate allows older test doubles and callers to
// continue using only wallet ledger support.
type FinancialLedgerWriter interface {
	WalletLedgerWriter
	CashLedgerWriter
	SubscriptionLedgerWriter
	AffiliateLedgerWriter
}

// WalletLedgerOpeningWriter records the zero-balance anchor for users created
// after the foundation migration. It is separate from WalletLedgerWriter so
// existing staged writers and test doubles remain source compatible.
type WalletLedgerOpeningWriter interface {
	EnsureOpeningBalance(ctx context.Context, userID int64, balance float64) error
}
