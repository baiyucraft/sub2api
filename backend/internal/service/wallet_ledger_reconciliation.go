package service

import (
	"context"
	"errors"
	"math"
)

var (
	ErrWalletLedgerReconciliationInvalidTolerance = errors.New("wallet ledger reconciliation tolerance must be finite and nonnegative")
	ErrWalletLedgerReconciliationInvalidLimit     = errors.New("wallet ledger reconciliation limit must be positive")
)

// WalletLedgerReconciliationEntry reports one user whose current wallet balance
// differs from the opening snapshot plus posted wallet ledger entries.
type WalletLedgerReconciliationEntry struct {
	UserID           int64   `json:"user_id"`
	OpeningBalance   float64 `json:"opening_balance"`
	ExpectedBalance  float64 `json:"expected_balance"`
	ActualBalance    float64 `json:"actual_balance"`
	Difference       float64 `json:"difference"`
	LedgerEntryCount int64   `json:"ledger_entry_count"`
}

// WalletLedgerReconciliationRepository is intentionally read-only. Writers are
// introduced in later rollout stages after the opening snapshot is verified.
type WalletLedgerReconciliationRepository interface {
	ListMismatches(ctx context.Context, tolerance float64, limit int) ([]WalletLedgerReconciliationEntry, error)
}

// WalletLedgerReconciliationService exposes bounded, read-only accounting checks.
type WalletLedgerReconciliationService struct {
	repo WalletLedgerReconciliationRepository
}

func NewWalletLedgerReconciliationService(repo WalletLedgerReconciliationRepository) *WalletLedgerReconciliationService {
	return &WalletLedgerReconciliationService{repo: repo}
}

func (s *WalletLedgerReconciliationService) ListMismatches(ctx context.Context, tolerance float64, limit int) ([]WalletLedgerReconciliationEntry, error) {
	if math.IsNaN(tolerance) || math.IsInf(tolerance, 0) || tolerance < 0 {
		return nil, ErrWalletLedgerReconciliationInvalidTolerance
	}
	if limit <= 0 {
		return nil, ErrWalletLedgerReconciliationInvalidLimit
	}
	if s == nil || s.repo == nil {
		return nil, errors.New("wallet ledger reconciliation repository is nil")
	}
	return s.repo.ListMismatches(ctx, tolerance, limit)
}
