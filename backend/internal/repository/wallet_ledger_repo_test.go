package repository

import (
	"context"
	"regexp"
	"strings"
	"testing"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/DATA-DOG/go-sqlmock"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

func newWalletLedgerWriterSQLMock(t *testing.T) (*walletLedgerWriter, sqlmock.Sqlmock, func()) {
	t.Helper()
	db, mock, err := sqlmock.New()
	if err != nil {
		t.Fatal(err)
	}
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	return &walletLedgerWriter{client: client}, mock, func() {
		_ = client.Close()
		_ = db.Close()
	}
}

func TestWalletLedgerWriterWritesEntry(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	sourceID := int64(81)
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO wallet_ledger")).
		WithArgs(int64(7), "gift", "credit", 20.0, at, "admin_balance_adjustment", &sourceID, "admin-balance:key-1", "admin", int64(99), "campaign", 10.0, 30.0).
		WillReturnResult(sqlmock.NewResult(1, 1))

	err := writer.Write(context.Background(), service.WalletLedgerEntry{
		UserID: 7, EventKind: "gift", Direction: "credit", Amount: 20,
		EffectiveAt: at, SourceType: "admin_balance_adjustment", SourceID: &sourceID,
		OperationID: "admin-balance:key-1", ActorType: "admin", ActorID: walletPtrInt64(99),
		Reason: "campaign", BalanceBefore: 10, BalanceAfter: 30,
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerWriterBoundsOnlyReasonProjection(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	limit := strings.Repeat("账", 499) + "💸"
	entry := service.WalletLedgerEntry{
		UserID: 7, EventKind: "gift", Direction: "credit", Amount: 20,
		EffectiveAt: at, SourceType: "admin_balance_adjustment", OperationID: "admin-balance:key-1",
		Reason: limit + "尾部", BalanceBefore: 10, BalanceAfter: 30,
	}
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO wallet_ledger")).
		WithArgs(int64(7), "gift", "credit", 20.0, at, "admin_balance_adjustment", nil, entry.OperationID, "", nil, limit, 10.0, 30.0).
		WillReturnResult(sqlmock.NewResult(1, 1))

	if err := writer.Write(context.Background(), entry); err != nil {
		t.Fatal(err)
	}
	if !strings.HasSuffix(entry.Reason, "尾部") {
		t.Fatal("source note changed")
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerWriterRejectsOperationConflict(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO wallet_ledger")).
		WithArgs(int64(7), "gift", "credit", 20.0, at, "admin_balance_adjustment", nil, "admin-balance:key-1", "", nil, "changed", 10.0, 30.0).
		WillReturnResult(sqlmock.NewResult(0, 0))

	err := writer.Write(context.Background(), service.WalletLedgerEntry{
		UserID: 7, EventKind: "gift", Direction: "credit", Amount: 20,
		EffectiveAt: at, SourceType: "admin_balance_adjustment", OperationID: "admin-balance:key-1",
		Reason: "changed", BalanceBefore: 10, BalanceAfter: 30,
	})
	if err == nil || !regexp.MustCompile("operation id conflict").MatchString(err.Error()) {
		t.Fatalf("error=%v, want operation id conflict", err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerWriterWritesCostEntry(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	userID := int64(7)
	sourceID := int64(81)
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO cost_ledger")).
		WithArgs(&userID, "admin_gift", 20.0, "admin_balance_adjustment", &sourceID, "admin-balance:key-1", at, nil).
		WillReturnResult(sqlmock.NewResult(1, 1))

	err := writer.WriteCost(context.Background(), service.CostLedgerEntry{
		UserID: &userID, Category: service.ExtraCostCategoryAdminGift, Amount: 20,
		SourceType: "admin_balance_adjustment", SourceID: &sourceID,
		OperationID: "admin-balance:key-1", EffectiveAt: at,
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerWriterRejectsCostOperationConflict(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO cost_ledger")).
		WithArgs(nil, "signup_gift", 1.0, "signup_gift", nil, "signup-gift:7", at, nil).
		WillReturnResult(sqlmock.NewResult(0, 0))

	err := writer.WriteCost(context.Background(), service.CostLedgerEntry{
		Category: service.ExtraCostCategorySignupGift, Amount: 1,
		SourceType: "signup_gift", OperationID: "signup-gift:7", EffectiveAt: at,
	})
	if err == nil || !regexp.MustCompile("cost ledger operation id conflict").MatchString(err.Error()) {
		t.Fatalf("error=%v, want cost ledger operation id conflict", err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerWriterWritesFinancialProjections(t *testing.T) {
	writer, mock, cleanup := newWalletLedgerWriterSQLMock(t)
	defer cleanup()
	at := time.Date(2026, 12, 20, 1, 2, 3, 0, time.UTC)
	orderID := int64(81)
	subID := int64(91)
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO cash_ledger")).
		WithArgs(&orderID, "payment_settled", 980.0, 1000.0, 0.0, "CNY", "payment-order:81:cash-settlement", at, `{"bonus_amount":20}`).
		WillReturnResult(sqlmock.NewResult(1, 1))
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO subscription_ledger")).
		WithArgs(int64(7), &subID, "subscription_purchase", 30.0, "payment_order", &orderID, "payment-order:81:subscription-assignment", at, `{"group_id":3}`).
		WillReturnResult(sqlmock.NewResult(1, 1))
	mock.ExpectExec(regexp.QuoteMeta("INSERT INTO affiliate_ledger")).
		WithArgs(int64(9), "rebate_accrual", "credit", 20.0, &orderID, "payment-order:81:affiliate-accrual", at, `{"invitee_user_id":7}`).
		WillReturnResult(sqlmock.NewResult(1, 1))

	if err := writer.WriteCashLedger(context.Background(), service.CashLedgerEntry{
		OrderID: &orderID, EventKind: "payment_settled", PayAmount: 980, CreditedAmount: 1000,
		Currency: "CNY", OperationID: "payment-order:81:cash-settlement", EffectiveAt: at,
		MetadataJSON: `{"bonus_amount":20}`,
	}); err != nil {
		t.Fatal(err)
	}
	if err := writer.WriteSubscriptionLedger(context.Background(), service.SubscriptionLedgerEntry{
		UserID: 7, SubscriptionID: &subID, EventKind: "subscription_purchase", Quantity: 30,
		SourceType: "payment_order", SourceID: &orderID, OperationID: "payment-order:81:subscription-assignment",
		EffectiveAt: at, MetadataJSON: `{"group_id":3}`,
	}); err != nil {
		t.Fatal(err)
	}
	if err := writer.WriteAffiliateLedger(context.Background(), service.AffiliateLedgerEntry{
		UserID: 9, EventKind: "rebate_accrual", Direction: "credit", Amount: 20, SourceID: &orderID,
		OperationID: "payment-order:81:affiliate-accrual", EffectiveAt: at, MetadataJSON: `{"invitee_user_id":7}`,
	}); err != nil {
		t.Fatal(err)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func walletPtrInt64(v int64) *int64 { return &v }
