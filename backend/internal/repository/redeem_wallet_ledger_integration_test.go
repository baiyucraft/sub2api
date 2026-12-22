//go:build integration

package repository

import (
	"context"
	"errors"
	"strings"
	"testing"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

type rejectingRedeemWalletLedger struct {
	err error
}

func (w rejectingRedeemWalletLedger) Write(ctx context.Context, _ service.WalletLedgerEntry) error {
	if dbent.TxFromContext(ctx) == nil {
		return errors.New("redemption did not pass the Ent transaction to the wallet ledger")
	}
	return w.err
}

func TestRedeemNegativeBalancePostsOnlyActualDebit(t *testing.T) {
	ctx := context.Background()
	client := testEntClient(t)
	user, err := client.User.Create().
		SetEmail("negative-redeem-wallet-ledger@example.com").
		SetPasswordHash("test").SetBalance(4).SetTotalRecharged(11).Save(ctx)
	require.NoError(t, err)
	codes := NewRedeemCodeRepository(client)

	note := strings.Repeat("账", 501)
	code := &service.RedeemCode{
		Code: "negative-redeem-wallet-ledger", Type: service.RedeemTypeBalance,
		Value: -7, Status: service.StatusUnused, Notes: note,
	}
	t.Cleanup(func() {
		_, err := integrationDB.ExecContext(ctx, `DELETE FROM wallet_ledger WHERE user_id = $1`, user.ID)
		require.NoError(t, err)
		_, err = integrationDB.ExecContext(ctx, `DELETE FROM redeem_codes WHERE code = $1`, code.Code)
		require.NoError(t, err)
		_, err = integrationDB.ExecContext(ctx, `DELETE FROM users WHERE id = $1`, user.ID)
		require.NoError(t, err)
	})
	require.NoError(t, codes.Create(ctx, code))
	redeem := service.NewRedeemService(codes, NewUserRepository(client, integrationDB), nil, nil, nil, client, nil, nil)
	ledgerErr := errors.New("test wallet ledger write failure")
	redeem.SetWalletLedgerWriter(rejectingRedeemWalletLedger{err: ledgerErr})
	_, err = redeem.RedeemForAdminFulfillment(ctx, user.ID, code.Code)
	require.ErrorIs(t, err, ledgerErr)
	stillUnused, err := codes.GetByCode(ctx, code.Code)
	require.NoError(t, err)
	require.Equal(t, service.StatusUnused, stillUnused.Status)
	beforeRetry, err := client.User.Get(ctx, user.ID)
	require.NoError(t, err)
	require.Equal(t, float64(4), beforeRetry.Balance)
	require.Equal(t, float64(11), beforeRetry.TotalRecharged)

	redeem.SetWalletLedgerWriter(NewWalletLedgerWriter(client))
	result, err := redeem.RedeemForAdminFulfillment(ctx, user.ID, code.Code)
	require.NoError(t, err)
	require.Equal(t, service.StatusUsed, result.Status)
	require.Equal(t, note, result.Notes)

	got, err := client.User.Get(ctx, user.ID)
	require.NoError(t, err)
	require.Zero(t, got.Balance)
	require.Equal(t, float64(11), got.TotalRecharged)

	var direction, reason string
	var amount, before, after float64
	err = integrationDB.QueryRowContext(ctx, `
		SELECT direction, amount, balance_before, balance_after, reason
		FROM wallet_ledger WHERE user_id = $1 AND source_type = 'redeem_code' AND source_id = $2
	`, user.ID, result.ID).Scan(&direction, &amount, &before, &after, &reason)
	require.NoError(t, err)
	require.Equal(t, "debit", direction)
	require.Equal(t, float64(4), amount)
	require.Equal(t, float64(4), before)
	require.Zero(t, after)
	require.Equal(t, strings.Repeat("账", 500), reason)

	_, err = redeem.RedeemForAdminFulfillment(ctx, user.ID, code.Code)
	require.ErrorIs(t, err, service.ErrRedeemCodeUsed)
	var ledgerCount int
	require.NoError(t, integrationDB.QueryRowContext(ctx, `SELECT count(*) FROM wallet_ledger WHERE user_id = $1`, user.ID).Scan(&ledgerCount))
	require.Equal(t, 1, ledgerCount)
}
