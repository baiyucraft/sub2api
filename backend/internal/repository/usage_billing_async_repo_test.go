//go:build unit

package repository

import (
	"context"
	"database/sql"
	"regexp"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"

	"github.com/Wei-Shaw/sub2api/internal/service"
)

const asyncSettlementLookupSQL = `(?s)SELECT id, status, request_fingerprint, result\s+FROM usage_billing_settlements\s+WHERE request_id = \$1 AND api_key_id = \$2`
const asyncSettlementHealthSQL = `(?s)SELECT\s+COUNT\(\*\) FILTER \(WHERE status = 'pending'\),\s+COUNT\(\*\) FILTER \(WHERE status = 'processing'\),\s+MIN\(created_at\) FILTER \(WHERE status IN \('pending', 'processing'\)\)\s+FROM usage_billing_settlements`

func newAsyncUsageBillingRepositoryForTest(db *sql.DB) *asyncUsageBillingRepository {
	return &asyncUsageBillingRepository{
		db:        db,
		wake:      make(chan struct{}, 1),
		waiters:   make(map[int64][]chan asyncSettlementResult),
		completed: make(map[int64]asyncSettlementResult),
	}
}

func TestAsyncUsageBillingRepositoryHealthRejectsQueueDepthOverLimit(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()

	repo := newAsyncUsageBillingRepositoryForTest(db)
	mock.ExpectQuery(asyncSettlementHealthSQL).
		WillReturnRows(sqlmock.NewRows([]string{"pending", "processing", "oldest"}).AddRow(20000, 1, time.Now()))

	health, err := repo.Health(context.Background())
	require.NoError(t, err)
	require.Equal(t, 20001, health["active"])
	require.False(t, health["healthy"].(bool))
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAsyncUsageBillingRepositoryHealthRejectsOldestPendingOverThirtySeconds(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()

	repo := newAsyncUsageBillingRepositoryForTest(db)
	mock.ExpectQuery(asyncSettlementHealthSQL).
		WillReturnRows(sqlmock.NewRows([]string{"pending", "processing", "oldest"}).AddRow(1, 0, time.Now().Add(-usageBillingSettlementMaxAge-time.Second)))

	health, err := repo.Health(context.Background())
	require.NoError(t, err)
	require.False(t, health["healthy"].(bool))
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAsyncUsageBillingRepositoryRejectsNewChargeWhenAdmissionClosed(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()

	repo := newAsyncUsageBillingRepositoryForTest(db)
	cmd := &service.UsageBillingCommand{RequestID: "new-request", APIKeyID: 42, UserID: 7, BalanceCost: 1}
	mock.ExpectQuery(regexp.QuoteMeta("SELECT id, status, request_fingerprint, result FROM usage_billing_settlements WHERE request_id = $1 AND api_key_id = $2")).
		WithArgs(cmd.RequestID, cmd.APIKeyID).
		WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery(asyncSettlementHealthSQL).
		WillReturnRows(sqlmock.NewRows([]string{"pending", "processing", "oldest"}).AddRow(20001, 0, time.Now()))

	_, _, err = repo.enqueue(context.Background(), cmd)
	require.ErrorIs(t, err, service.ErrUsageBillingSettlementUnavailable)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAsyncUsageBillingRepositoryAllowsDurableRetryWhenAdmissionClosed(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()

	repo := newAsyncUsageBillingRepositoryForTest(db)
	cmd := &service.UsageBillingCommand{RequestID: "retry-request", APIKeyID: 42, UserID: 7, RequestFingerprint: "fingerprint"}
	mock.ExpectQuery(regexp.QuoteMeta("SELECT id, status, request_fingerprint, result FROM usage_billing_settlements WHERE request_id = $1 AND api_key_id = $2")).
		WithArgs(cmd.RequestID, cmd.APIKeyID).
		WillReturnRows(sqlmock.NewRows([]string{"id", "status", "request_fingerprint", "result"}).AddRow(9, "processing", cmd.RequestFingerprint, nil))

	id, result, err := repo.enqueue(context.Background(), cmd)
	require.NoError(t, err)
	require.Equal(t, int64(9), id)
	require.Nil(t, result)
	require.NoError(t, mock.ExpectationsWereMet())
}
