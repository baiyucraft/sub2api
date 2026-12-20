package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

type signupGiftLedgerWriterStub struct {
	entries        []WalletLedgerEntry
	openingUsers   []int64
	openingBalance []float64
	err            error
}

func (s *signupGiftLedgerWriterStub) EnsureOpeningBalance(_ context.Context, userID int64, balance float64) error {
	s.openingUsers = append(s.openingUsers, userID)
	s.openingBalance = append(s.openingBalance, balance)
	return nil
}

func (s *signupGiftLedgerWriterStub) Write(_ context.Context, entry WalletLedgerEntry) error {
	if s.err != nil {
		return s.err
	}
	s.entries = append(s.entries, entry)
	return nil
}

func TestAuthServiceRecordSignupGiftWritesLedgerAndCost(t *testing.T) {
	costRepo := &extraCostRepositoryStub{}
	ledger := &signupGiftLedgerWriterStub{}
	svc := &AuthService{
		walletLedgerWriter: ledger,
		extraCostService:   NewExtraCostService(costRepo),
	}
	user := &User{ID: 42, Balance: 20}

	require.NoError(t, svc.recordSignupGift(context.Background(), user))
	require.Equal(t, []int64{42}, ledger.openingUsers)
	require.Equal(t, []float64{0}, ledger.openingBalance)
	require.Len(t, ledger.entries, 1)
	require.Equal(t, "signup_gift", ledger.entries[0].EventKind)
	require.Equal(t, "signup_gift", ledger.entries[0].SourceType)
	require.Equal(t, "signup-gift:42", ledger.entries[0].OperationID)
	require.Equal(t, 20.0, ledger.entries[0].Amount)
	require.Equal(t, ExtraCostCategorySignupGift, costRepo.created.Category)
	require.Equal(t, 20.0, costRepo.created.Amount)
	require.Equal(t, "signup-gift:42", costRepo.created.IdempotencyKey)
}

func TestAuthServiceRecordSignupGiftSkipsZeroBalance(t *testing.T) {
	ledger := &signupGiftLedgerWriterStub{}
	svc := &AuthService{walletLedgerWriter: ledger, extraCostService: NewExtraCostService(&extraCostRepositoryStub{})}
	require.NoError(t, svc.recordSignupGift(context.Background(), &User{ID: 42}))
	require.Empty(t, ledger.entries)
	require.Equal(t, []int64{42}, ledger.openingUsers)
}

func TestAuthServiceRecordSignupGiftStopsOnLedgerFailure(t *testing.T) {
	ledger := &signupGiftLedgerWriterStub{err: errors.New("ledger unavailable")}
	costRepo := &extraCostRepositoryStub{}
	svc := &AuthService{walletLedgerWriter: ledger, extraCostService: NewExtraCostService(costRepo)}
	require.Error(t, svc.recordSignupGift(context.Background(), &User{ID: 42, Balance: 20}))
	require.Zero(t, costRepo.created.ID)
}

func TestSignupGiftCostRuleVersionIsStable(t *testing.T) {
	costRepo := &extraCostRepositoryStub{}
	svc := &AuthService{extraCostService: NewExtraCostService(costRepo)}
	svc.walletLedgerWriter = &signupGiftLedgerWriterStub{}
	require.NoError(t, svc.recordSignupGift(context.Background(), &User{ID: 7, Balance: 1.25}))
	require.Equal(t, "signup-gift-cost-v1", costRepo.created.RuleVersion)
	require.WithinDuration(t, time.Now(), costRepo.created.CreatedAt, 2*time.Second)
}
