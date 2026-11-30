//go:build integration || distribution_postgres

package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func testBatchImageSettlementUsageOutbox(t *testing.T, db *sql.DB) {
	ctx := context.Background()
	repo := NewBatchImageRepository(db)
	identity := fmt.Sprintf("batch-image-outbox-%d", time.Now().UnixNano())
	var userID, keyID, accountID int64
	require.NoError(t, db.QueryRowContext(ctx, `INSERT INTO users (email, password_hash, balance) VALUES ($1, 'test-password-hash', 10) RETURNING id`, identity+"@example.com").Scan(&userID))
	require.NoError(t, db.QueryRowContext(ctx, `INSERT INTO api_keys (user_id, key, name) VALUES ($1, $2, $2) RETURNING id`, userID, identity).Scan(&keyID))
	require.NoError(t, db.QueryRowContext(ctx, `INSERT INTO accounts (name, platform, type) VALUES ($1, 'gemini', 'apikey') RETURNING id`, identity).Scan(&accountID))
	t.Cleanup(func() {
		_, err := db.ExecContext(ctx, `DELETE FROM users WHERE id = $1`, userID)
		require.NoError(t, err)
		_, err = db.ExecContext(ctx, `DELETE FROM accounts WHERE id = $1`, accountID)
		require.NoError(t, err)
	})
	price := 0.06
	billing := NewUsageBillingRepository(nil, db)

	for index, tt := range []struct {
		name        string
		salesCost   float64
		price       *float64
		failInsert  bool
		failCapture bool
		oldCapture  bool
	}{
		{name: "full price", salesCost: 0.50, price: &price},
		{name: "discounted with retry", salesCost: 0.10, price: &price, failInsert: true},
		{name: "unknown upstream price", salesCost: 0.30},
		{name: "failed capture rolls back pending usage and concurrent retry settles once", salesCost: 0.30, price: &price, failCapture: true},
		{name: "already captured under the old release before finishing", salesCost: 0.30, price: &price, oldCapture: true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			batchID := fmt.Sprintf("imgbatch_outbox_%d_%d", userID, index)
			job, err := repo.CreateBatchImageJob(ctx, service.CreateBatchImageJobParams{
				BatchID: batchID, UserID: userID, APIKeyID: &keyID, AccountID: &accountID,
				Provider: service.BatchImageProviderGeminiAPI, Model: "gemini-image",
				Status: service.BatchImageJobStatusSettling, ItemCount: 2, SuccessCount: 2,
				UpstreamUnitPrice: tt.price,
			})
			require.NoError(t, err)
			require.Equal(t, tt.price, job.UpstreamUnitPrice)
			t.Cleanup(func() {
				_, err := db.ExecContext(ctx, `DELETE FROM batch_image_jobs WHERE batch_id = $1`, batchID)
				require.NoError(t, err)
			})
			for customID, imageCount := range map[string]int{"single": 1, "double": 2} {
				_, err := repo.CreateBatchImageItem(ctx, service.CreateBatchImageItemParams{
					JobID: batchID, CustomID: customID, Status: service.BatchImageItemStatusSuccess, ImageCount: imageCount,
				})
				require.NoError(t, err)
			}
			requestID := service.BatchImageCaptureRequestID(batchID)
			var openingBalance float64
			require.NoError(t, db.QueryRowContext(ctx, `SELECT balance FROM users WHERE id = $1`, userID).Scan(&openingBalance))
			const holdAmount = 1.0
			reserve := &service.BatchImageBalanceHoldCommand{
				UserID: userID, APIKeyID: keyID, BatchID: batchID, HoldAmount: holdAmount,
				RequestID: service.BatchImageHoldRequestID(batchID), RequestPayloadHash: "job-request",
			}
			if !tt.failCapture {
				_, err := billing.ReserveBatchImageBalance(ctx, reserve)
				require.NoError(t, err)
			}
			manifest := "manifest-" + batchID
			capture := &service.BatchImageBalanceHoldCommand{
				UserID: userID, APIKeyID: keyID, BatchID: batchID, HoldAmount: holdAmount,
				RequestID: requestID, RequestPayloadHash: manifest, ActualAmount: tt.salesCost,
			}
			if tt.oldCapture {
				captured, err := billing.CaptureBatchImageBalance(ctx, capture)
				require.NoError(t, err)
				require.True(t, captured.Applied)
				_, err = db.ExecContext(ctx, `
WITH moved AS (
	DELETE FROM usage_billing_dedup WHERE request_id = $1 AND api_key_id = $2
	RETURNING request_id, api_key_id, request_fingerprint, created_at
)
INSERT INTO usage_billing_dedup_archive (request_id, api_key_id, request_fingerprint, created_at)
SELECT request_id, api_key_id, request_fingerprint, created_at FROM moved`, requestID, keyID)
				require.NoError(t, err)
			}
			usageUserID := userID
			if tt.failInsert {
				usageUserID = -1
			}
			imageSize := "1K"
			params := service.MarkBatchImageJobSettledParams{
				BatchID: batchID, ActualCost: tt.salesCost, ManifestHash: manifest, UpstreamUnitPrice: job.UpstreamUnitPrice,
				BalanceCapture: capture,
				UsageLog: &service.UsageLog{
					UserID: usageUserID, APIKeyID: keyID, AccountID: accountID, Model: job.Model,
					RequestID: requestID, ImageCount: 2, ImageSize: &imageSize,
					ActualCost: tt.salesCost, TotalCost: tt.salesCost, CreatedAt: time.Now(),
				},
			}
			var count int
			if tt.failCapture {
				err := repo.MarkBatchImageJobSettled(ctx, params)
				require.ErrorIs(t, err, service.ErrBatchImageSettlementBillingFailed)
				stillSettling, err := repo.GetBatchImageJobByBatchID(ctx, batchID)
				require.NoError(t, err)
				require.Equal(t, service.BatchImageJobStatusSettling, stillSettling.Status)
				require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM batch_image_usage_outbox WHERE batch_id = $1`, batchID).Scan(&count))
				require.Zero(t, count)
				require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM usage_billing_dedup WHERE request_id = $1 AND api_key_id = $2`, requestID, keyID).Scan(&count))
				require.Zero(t, count)
				require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM batch_image_events WHERE job_id = $1 AND event_type = 'settlement_completed'`, batchID).Scan(&count))
				require.Zero(t, count)
				_, err = billing.ReserveBatchImageBalance(ctx, reserve)
				require.NoError(t, err)
				settled := make(chan error, 2)
				start := make(chan struct{})
				for range 2 {
					go func() {
						<-start
						settled <- repo.MarkBatchImageJobSettled(ctx, params)
					}()
				}
				close(start)
				first, second := <-settled, <-settled
				require.Truef(t, (first == nil && errors.Is(second, service.ErrBatchImageAlreadySettled)) ||
					(second == nil && errors.Is(first, service.ErrBatchImageAlreadySettled)), "first=%v second=%v", first, second)
			} else {
				require.NoError(t, repo.MarkBatchImageJobSettled(ctx, params))
			}
			job, err = repo.GetBatchImageJobByBatchID(ctx, batchID)
			require.NoError(t, err)
			require.Equal(t, service.BatchImageJobStatusCompleted, job.Status)
			var balance, frozen float64
			require.NoError(t, db.QueryRowContext(ctx, `SELECT balance, frozen_balance FROM users WHERE id = $1`, userID).Scan(&balance, &frozen))
			require.InDelta(t, openingBalance-tt.salesCost, balance, 1e-10)
			require.Zero(t, frozen)
			if tt.oldCapture {
				require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM usage_billing_dedup WHERE request_id = $1 AND api_key_id = $2`, requestID, keyID).Scan(&count))
				require.Zero(t, count)
			}
			require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM batch_image_usage_outbox WHERE batch_id = $1`, batchID).Scan(&count))
			require.Equal(t, 1, count)
			if tt.failInsert {
				require.ErrorContains(t, repo.FlushBatchImageUsageOutbox(ctx, 10), "insert settlement usage")
				require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM usage_logs WHERE request_id = $1`, requestID).Scan(&count))
				require.Zero(t, count)
				_, err = db.ExecContext(ctx, `
UPDATE batch_image_usage_outbox SET payload = jsonb_set(payload, '{UserID}', to_jsonb($2::bigint)), next_attempt_at = NOW()
WHERE batch_id = $1`, batchID, userID)
				require.NoError(t, err)
			}
			require.NoError(t, repo.FlushBatchImageUsageOutbox(ctx, 10))
			require.ErrorIs(t, repo.MarkBatchImageJobSettled(ctx, params), service.ErrBatchImageAlreadySettled)
			require.NoError(t, repo.FlushBatchImageUsageOutbox(ctx, 10))
			require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM usage_logs WHERE request_id = $1`, requestID).Scan(&count))
			require.Equal(t, 1, count)
			require.NoError(t, db.QueryRowContext(ctx, `SELECT count(*) FROM batch_image_usage_outbox WHERE batch_id = $1`, batchID).Scan(&count))
			require.Zero(t, count)
			var salesCost float64
			var upstreamCost *float64
			var upstreamUnknown bool
			require.NoError(t, db.QueryRowContext(ctx, `
SELECT actual_cost, account_stats_cost, upstream_cost_unknown FROM usage_logs WHERE request_id = $1`, requestID).
				Scan(&salesCost, &upstreamCost, &upstreamUnknown))
			require.InDelta(t, tt.salesCost, salesCost, 1e-10)
			require.Equal(t, tt.price == nil, upstreamUnknown)
			if tt.price == nil {
				require.Nil(t, upstreamCost)
			} else {
				require.NotNil(t, upstreamCost)
				require.InDelta(t, 0.18, *upstreamCost, 1e-10)
			}
		})
	}
}
