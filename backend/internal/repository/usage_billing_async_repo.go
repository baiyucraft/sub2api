package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

const (
	usageBillingSettlementBatchSize = 128
	usageBillingSettlementLease     = 30 * time.Second
	usageBillingSettlementPoll      = 100 * time.Millisecond
	usageBillingSettlementMaxRetry  = 8
	usageBillingSettlementMaxActive = 20000
	usageBillingSettlementMaxAge    = 30 * time.Second
)

type asyncUsageBillingRepository struct {
	base *usageBillingRepository
	db   *sql.DB

	wake chan struct{}
	stop chan struct{}
	done chan struct{}

	mu        sync.Mutex
	waiters   map[int64][]chan asyncSettlementResult
	completed map[int64]asyncSettlementResult
}

type asyncSettlementResult struct {
	result *service.UsageBillingApplyResult
	err    error
}

type asyncSettlementRow struct {
	id       int64
	userID   int64
	cmd      *service.UsageBillingCommand
	attempts int
}

// NewAsyncUsageBillingRepository creates the production repository. Commands
// are persisted before the worker invokes the existing atomic repository, so a
// restart can recover pending and expired processing rows.
func NewAsyncUsageBillingRepository(_ *dbent.Client, db *sql.DB) service.UsageBillingBatchRepository {
	r := &asyncUsageBillingRepository{
		base:      &usageBillingRepository{db: db},
		db:        db,
		wake:      make(chan struct{}, 1),
		stop:      make(chan struct{}),
		done:      make(chan struct{}),
		waiters:   make(map[int64][]chan asyncSettlementResult),
		completed: make(map[int64]asyncSettlementResult),
	}
	go r.worker()
	return r
}

func (r *asyncUsageBillingRepository) Apply(ctx context.Context, cmd *service.UsageBillingCommand) (*service.UsageBillingApplyResult, error) {
	if cmd == nil {
		return &service.UsageBillingApplyResult{}, nil
	}
	cmd.Normalize()
	if strings.TrimSpace(cmd.RequestID) == "" {
		return nil, service.ErrUsageBillingRequestIDRequired
	}
	id, existing, err := r.enqueue(ctx, cmd)
	if err != nil {
		return nil, err
	}
	if existing != nil {
		return existing.result, existing.err
	}
	ch := make(chan asyncSettlementResult, 1)
	if out, ok := r.addWaiter(id, ch); ok {
		return out.result, out.err
	}
	select {
	case out := <-ch:
		return out.result, out.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (r *asyncUsageBillingRepository) ApplyBatch(ctx context.Context, cmds []*service.UsageBillingCommand) ([]service.UsageBillingBatchOutcome, error) {
	if len(cmds) == 0 {
		return nil, nil
	}
	out := make([]service.UsageBillingBatchOutcome, len(cmds))
	for i, cmd := range cmds {
		result, err := r.Apply(ctx, cmd)
		out[i] = service.UsageBillingBatchOutcome{Result: result, Err: err}
		if err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (r *asyncUsageBillingRepository) ReserveBatchImageBalance(ctx context.Context, cmd *service.BatchImageBalanceHoldCommand) (*service.BatchImageBalanceHoldResult, error) {
	return r.base.ReserveBatchImageBalance(ctx, cmd)
}
func (r *asyncUsageBillingRepository) CaptureBatchImageBalance(ctx context.Context, cmd *service.BatchImageBalanceHoldCommand) (*service.BatchImageBalanceHoldResult, error) {
	return r.base.CaptureBatchImageBalance(ctx, cmd)
}
func (r *asyncUsageBillingRepository) ReleaseBatchImageBalance(ctx context.Context, cmd *service.BatchImageBalanceHoldCommand) (*service.BatchImageBalanceHoldResult, error) {
	return r.base.ReleaseBatchImageBalance(ctx, cmd)
}

func (r *asyncUsageBillingRepository) enqueue(ctx context.Context, cmd *service.UsageBillingCommand) (int64, *asyncSettlementResult, error) {
	payload, err := json.Marshal(cmd)
	if err != nil {
		return 0, nil, err
	}
	operationID := service.LedgerOperationID("usage-billing", fmt.Sprint(cmd.APIKeyID), cmd.RequestID)
	var id int64
	var status, fingerprint string
	var resultJSON []byte
	// Idempotent retries of rows already durable in the queue must continue to
	// work even while admission is closed.  Only genuinely new charges pass the
	// health gate below.
	err = r.db.QueryRowContext(ctx, `
		SELECT id, status, request_fingerprint, result
		FROM usage_billing_settlements
		WHERE request_id = $1 AND api_key_id = $2
	`, cmd.RequestID, cmd.APIKeyID).Scan(&id, &status, &fingerprint, &resultJSON)
	if err == nil {
		if strings.TrimSpace(fingerprint) != strings.TrimSpace(cmd.RequestFingerprint) {
			return 0, nil, service.ErrUsageBillingRequestConflict
		}
		if status == "applied" || status == "failed" {
			return id, decodeSettlementResult(status, resultJSON), nil
		}
		select {
		case r.wake <- struct{}{}:
		default:
		}
		return id, nil, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return 0, nil, err
	}
	healthy, err := r.admissionHealthy(ctx)
	if err != nil {
		return 0, nil, err
	}
	if !healthy {
		return 0, nil, service.ErrUsageBillingSettlementUnavailable
	}
	err = r.db.QueryRowContext(ctx, `
		INSERT INTO usage_billing_settlements
		(user_id, request_id, api_key_id, request_fingerprint, operation_id, command)
		VALUES ($1, $2, $3, $4, $5, $6::jsonb)
		ON CONFLICT (request_id, api_key_id) DO UPDATE SET updated_at = usage_billing_settlements.updated_at
		RETURNING id, status, request_fingerprint, result
	`, cmd.UserID, cmd.RequestID, cmd.APIKeyID, cmd.RequestFingerprint, operationID, string(payload)).Scan(&id, &status, &fingerprint, &resultJSON)
	if err != nil {
		return 0, nil, err
	}
	if strings.TrimSpace(fingerprint) != strings.TrimSpace(cmd.RequestFingerprint) {
		return 0, nil, service.ErrUsageBillingRequestConflict
	}
	if status == "applied" || status == "failed" {
		return id, decodeSettlementResult(status, resultJSON), nil
	}
	select {
	case r.wake <- struct{}{}:
	default:
	}
	return id, nil, nil
}

func decodeSettlementResult(status string, payload []byte) *asyncSettlementResult {
	if status == "failed" {
		return &asyncSettlementResult{err: errors.New("usage billing settlement failed")}
	}
	var result service.UsageBillingApplyResult
	if err := json.Unmarshal(payload, &result); err != nil {
		return &asyncSettlementResult{err: err}
	}
	return &asyncSettlementResult{result: &result}
}

func (r *asyncUsageBillingRepository) addWaiter(id int64, ch chan asyncSettlementResult) (asyncSettlementResult, bool) {
	r.mu.Lock()
	if out, ok := r.completed[id]; ok {
		delete(r.completed, id)
		r.mu.Unlock()
		return out, true
	}
	r.waiters[id] = append(r.waiters[id], ch)
	r.mu.Unlock()
	return asyncSettlementResult{}, false
}

func (r *asyncUsageBillingRepository) notify(id int64, out asyncSettlementResult) {
	r.mu.Lock()
	waiters := r.waiters[id]
	delete(r.waiters, id)
	if len(waiters) == 0 {
		r.completed[id] = out
	}
	r.mu.Unlock()
	for _, ch := range waiters {
		ch <- out
	}
}

func (r *asyncUsageBillingRepository) worker() {
	defer close(r.done)
	ticker := time.NewTicker(usageBillingSettlementPoll)
	defer ticker.Stop()
	for {
		select {
		case <-r.stop:
			return
		case <-ticker.C:
		case <-r.wake:
		}
		r.processReady(context.Background())
	}
}

func (r *asyncUsageBillingRepository) processReady(ctx context.Context) {
	rows, err := r.claimReady(ctx)
	if err != nil {
		return
	}
	byUser := make(map[int64][]asyncSettlementRow)
	for _, row := range rows {
		byUser[row.userID] = append(byUser[row.userID], row)
	}
	for _, group := range byUser {
		cmds := make([]*service.UsageBillingCommand, len(group))
		for i := range group {
			cmds[i] = group[i].cmd
		}
		outcomes, applyErr := r.base.ApplyBatch(ctx, cmds)
		if applyErr != nil || len(outcomes) != len(group) {
			for _, row := range group {
				r.finish(row, nil, applyErr)
			}
			continue
		}
		for i, row := range group {
			r.finish(row, outcomes[i].Result, outcomes[i].Err)
		}
	}
}

func (r *asyncUsageBillingRepository) claimReady(ctx context.Context) ([]asyncSettlementRow, error) {
	tx, err := r.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	rows, err := tx.QueryContext(ctx, `
		SELECT id, user_id, command, attempts
		FROM usage_billing_settlements
		WHERE (status = 'pending' AND available_at <= NOW())
		   OR (status = 'processing' AND lease_until < NOW())
		ORDER BY id
		LIMIT $1
		FOR UPDATE SKIP LOCKED
	`, usageBillingSettlementBatchSize)
	if err != nil {
		return nil, err
	}
	var claimed []asyncSettlementRow
	for rows.Next() {
		var row asyncSettlementRow
		var payload []byte
		if err := rows.Scan(&row.id, &row.userID, &payload, &row.attempts); err != nil {
			rows.Close()
			return nil, err
		}
		if err := json.Unmarshal(payload, &row.cmd); err != nil {
			rows.Close()
			return nil, err
		}
		claimed = append(claimed, row)
	}
	rows.Close()
	for _, row := range claimed {
		if _, err := tx.ExecContext(ctx, `UPDATE usage_billing_settlements SET status='processing', attempts=attempts+1, lease_until=NOW()+$1::interval, updated_at=NOW() WHERE id=$2`, usageBillingSettlementLease.String(), row.id); err != nil {
			return nil, err
		}
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	return claimed, nil
}

func (r *asyncUsageBillingRepository) finish(row asyncSettlementRow, result *service.UsageBillingApplyResult, applyErr error) {
	if applyErr != nil && row.attempts+1 < usageBillingSettlementMaxRetry {
		_, _ = r.db.Exec(`UPDATE usage_billing_settlements SET status='pending', available_at=NOW()+INTERVAL '1 second', lease_until=NULL, last_error=$1, updated_at=NOW() WHERE id=$2`, applyErr.Error(), row.id)
		return
	}
	status := "applied"
	var payload []byte
	if applyErr != nil {
		status = "failed"
	} else {
		payload, _ = json.Marshal(result)
	}
	_, _ = r.db.Exec(`UPDATE usage_billing_settlements SET status=$1, result=$2::jsonb, lease_until=NULL, last_error=$3, updated_at=NOW() WHERE id=$4`, status, nullableJSON(payload), nullableError(applyErr), row.id)
	if applyErr != nil {
		r.notify(row.id, asyncSettlementResult{err: applyErr})
	} else {
		r.notify(row.id, asyncSettlementResult{result: result})
	}
}

func nullableJSON(payload []byte) any {
	if len(payload) == 0 {
		return nil
	}
	return string(payload)
}
func nullableError(err error) any {
	if err == nil {
		return nil
	}
	return err.Error()
}

// Health returns queue depth and oldest pending age for the admin health endpoint.
func (r *asyncUsageBillingRepository) Health(ctx context.Context) (map[string]any, error) {
	pending, processing, oldest, err := r.readQueueHealth(ctx)
	if err != nil {
		return nil, err
	}
	active := pending + processing
	healthy := active <= usageBillingSettlementMaxActive
	result := map[string]any{"pending": pending, "processing": processing, "active": active, "healthy": healthy}
	if oldest.Valid {
		age := time.Since(oldest.Time).Seconds()
		result["oldest_age_seconds"] = age
		if age > usageBillingSettlementMaxAge.Seconds() {
			healthy = false
			result["healthy"] = false
		}
	}
	return result, nil
}

func (r *asyncUsageBillingRepository) readQueueHealth(ctx context.Context) (pending, processing int, oldest sql.NullTime, err error) {
	if r == nil || r.db == nil {
		return 0, 0, sql.NullTime{}, errors.New("usage billing settlement db is nil")
	}
	err = r.db.QueryRowContext(ctx, `
		SELECT
			COUNT(*) FILTER (WHERE status = 'pending'),
			COUNT(*) FILTER (WHERE status = 'processing'),
			MIN(created_at) FILTER (WHERE status IN ('pending', 'processing'))
		FROM usage_billing_settlements
	`).Scan(&pending, &processing, &oldest)
	return
}

func (r *asyncUsageBillingRepository) admissionHealthy(ctx context.Context) (bool, error) {
	pending, processing, oldest, err := r.readQueueHealth(ctx)
	if err != nil {
		return false, err
	}
	if pending+processing > usageBillingSettlementMaxActive {
		return false, nil
	}
	return !oldest.Valid || time.Since(oldest.Time) <= usageBillingSettlementMaxAge, nil
}
