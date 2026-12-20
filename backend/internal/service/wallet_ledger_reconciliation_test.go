package service

import (
	"context"
	"errors"
	"testing"
)

type walletLedgerReconciliationRepositoryStub struct {
	entries   []WalletLedgerReconciliationEntry
	tolerance float64
	limit     int
}

func (r *walletLedgerReconciliationRepositoryStub) ListMismatches(_ context.Context, tolerance float64, limit int) ([]WalletLedgerReconciliationEntry, error) {
	r.tolerance = tolerance
	r.limit = limit
	return r.entries, nil
}

func TestWalletLedgerReconciliationServiceValidatesBounds(t *testing.T) {
	repo := &walletLedgerReconciliationRepositoryStub{}
	svc := NewWalletLedgerReconciliationService(repo)

	if _, err := svc.ListMismatches(context.Background(), -1, 10); !errors.Is(err, ErrWalletLedgerReconciliationInvalidTolerance) {
		t.Fatalf("negative tolerance error=%v", err)
	}
	if _, err := svc.ListMismatches(context.Background(), 0, 0); !errors.Is(err, ErrWalletLedgerReconciliationInvalidLimit) {
		t.Fatalf("zero limit error=%v", err)
	}
}

func TestWalletLedgerReconciliationServiceDelegatesBoundedRead(t *testing.T) {
	repo := &walletLedgerReconciliationRepositoryStub{entries: []WalletLedgerReconciliationEntry{{UserID: 7}}}
	svc := NewWalletLedgerReconciliationService(repo)

	entries, err := svc.ListMismatches(context.Background(), 0.01, 20)
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].UserID != 7 {
		t.Fatalf("entries=%+v", entries)
	}
	if repo.tolerance != 0.01 || repo.limit != 20 {
		t.Fatalf("delegation tolerance=%v limit=%d", repo.tolerance, repo.limit)
	}
}
