package service

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

type redeemSubscriptionLedgerCapture struct {
	entry SubscriptionLedgerEntry
}

func (w *redeemSubscriptionLedgerCapture) WriteSubscriptionLedger(_ context.Context, entry SubscriptionLedgerEntry) error {
	w.entry = entry
	return nil
}

func TestSubscriptionRedemptionLedgerUsesCodeID(t *testing.T) {
	ctx := context.Background()
	code := &RedeemCode{
		ID: 123, GroupID: redeemInt64Ptr(13),
		Code: strings.Repeat("X", 126) + "\aZ",
	}
	sub := UserSubscription{
		ID: 7, UserID: 11, GroupID: 13, Status: SubscriptionStatusActive,
		ExpiresAt: time.Now().AddDate(0, 0, 10),
	}
	repo := &lockingRenewalRepo{stale: sub, current: sub}
	writer := &redeemSubscriptionLedgerCapture{}
	svc := &RedeemService{
		subscriptionService:      NewSubscriptionService(nil, repo, nil, nil, nil),
		subscriptionLedgerWriter: writer,
	}

	require.NoError(t, svc.writeSubscriptionRedeemLedger(ctx, code, &sub, 1))
	require.Equal(t, "redeem-code:123:subscription", writer.entry.OperationID)
	require.Equal(t, float64(1), writer.entry.Quantity)
	require.Equal(t, &code.ID, writer.entry.SourceID)
	require.JSONEq(t, `{"group_id":13}`, writer.entry.MetadataJSON)

	require.NoError(t, svc.reduceOrCancelSubscription(ctx, sub.UserID, 1, code))
	require.Equal(t, "redeem-code:123:subscription-reduction", writer.entry.OperationID)
	require.Equal(t, float64(-1), writer.entry.Quantity)
	require.Equal(t, &code.ID, writer.entry.SourceID)
	require.JSONEq(t, `{"group_id":13}`, writer.entry.MetadataJSON)
	require.Contains(t, repo.current.Notes, code.Code)
}
