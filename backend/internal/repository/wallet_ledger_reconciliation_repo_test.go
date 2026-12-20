package repository

import (
	"context"
	"regexp"
	"testing"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

func TestWalletLedgerReconciliationRepositoryListMismatches(t *testing.T) {
	db, mock, err := sqlmock.New()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	repo := &walletLedgerReconciliationRepository{db: db}
	mock.ExpectQuery(regexp.QuoteMeta("WITH posted AS (")).
		WithArgs(0.00000001, 50).
		WillReturnRows(sqlmock.NewRows([]string{
			"user_id", "opening_balance", "expected_balance", "actual_balance", "difference", "ledger_entry_count",
		}).AddRow(7, 100.0, 120.0, 119.5, -0.5, 3))

	entries, err := repo.ListMismatches(context.Background(), 0.00000001, 50)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 {
		t.Fatalf("entries=%d, want 1", len(entries))
	}
	got := entries[0]
	if got != (service.WalletLedgerReconciliationEntry{
		UserID: 7, OpeningBalance: 100, ExpectedBalance: 120, ActualBalance: 119.5, Difference: -0.5, LedgerEntryCount: 3,
	}) {
		t.Fatalf("entry=%+v", got)
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}

func TestWalletLedgerReconciliationRepositoryReturnsQueryError(t *testing.T) {
	db, mock, err := sqlmock.New()
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	repo := &walletLedgerReconciliationRepository{db: db}
	mock.ExpectQuery(regexp.QuoteMeta("WITH posted AS (")).
		WithArgs(0.0, 10).
		WillReturnError(context.DeadlineExceeded)

	_, err = repo.ListMismatches(context.Background(), 0, 10)
	if err == nil {
		t.Fatal("expected query error")
	}
	if err := mock.ExpectationsWereMet(); err != nil {
		t.Fatal(err)
	}
}
