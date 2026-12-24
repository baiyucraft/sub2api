package repository

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"

	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/pkg/usagestats"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

type extraCostRepository struct {
	db *sql.DB
}

type extraCostExecutor interface {
	ExecContext(context.Context, string, ...any) (sql.Result, error)
	QueryContext(context.Context, string, ...any) (*sql.Rows, error)
}

func (r *extraCostRepository) executor(ctx context.Context) extraCostExecutor {
	if tx := dbent.TxFromContext(ctx); tx != nil {
		return tx.Client()
	}
	return r.db
}

type extraCostQueryRow struct {
	rows *sql.Rows
	err  error
}

func (r *extraCostRepository) queryRowContext(ctx context.Context, query string, args ...any) extraCostScanner {
	rows, err := r.executor(ctx).QueryContext(ctx, query, args...)
	if err != nil {
		return &extraCostQueryRow{err: err}
	}
	return &extraCostQueryRow{rows: rows}
}

func (q *extraCostQueryRow) Scan(dest ...any) error {
	if q.err != nil {
		return q.err
	}
	defer q.rows.Close()
	if !q.rows.Next() {
		if err := q.rows.Err(); err != nil {
			return err
		}
		return sql.ErrNoRows
	}
	return q.rows.Scan(dest...)
}

func NewExtraCostRepository(db *sql.DB) service.ExtraCostRepository {
	return &extraCostRepository{db: db}
}

func (r *extraCostRepository) List(ctx context.Context, filter service.ExtraCostFilter) ([]service.ExtraCostEntry, int64, error) {
	where := []string{"1=1"}
	args := make([]any, 0, 4)
	if filter.StartDate != nil {
		where = append(where, fmt.Sprintf("cost_date >= $%d", len(args)+1))
		args = append(args, filter.StartDate.Format("2006-01-02"))
	}
	if filter.EndDate != nil {
		where = append(where, fmt.Sprintf("cost_date < $%d", len(args)+1))
		args = append(args, filter.EndDate.Format("2006-01-02"))
	}
	if filter.Category != "" {
		where = append(where, fmt.Sprintf("category = $%d", len(args)+1))
		args = append(args, filter.Category)
	}
	whereSQL := strings.Join(where, " AND ")
	var total int64
	if err := r.queryRowContext(ctx, "SELECT COUNT(*) FROM extra_cost_entries WHERE "+whereSQL, args...).Scan(&total); err != nil {
		return nil, 0, err
	}
	page := filter.Page
	if page < 1 {
		page = 1
	}
	pageSize := filter.PageSize
	if pageSize < 1 || pageSize > service.ExtraCostMaxPageSize {
		pageSize = 20
	}
	args = append(args, pageSize, (page-1)*pageSize)
	query := `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, activity_reward_id, related_user_id, activity_type, redeem_code_id
		FROM extra_cost_entries WHERE ` + whereSQL + fmt.Sprintf(" ORDER BY created_at DESC, id DESC LIMIT $%d OFFSET $%d", len(args)-1, len(args))
	rows, err := r.executor(ctx).QueryContext(ctx, query, args...)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()
	items := make([]service.ExtraCostEntry, 0)
	for rows.Next() {
		entry, err := scanExtraCostRowOptions(rows, true, true)
		if err != nil {
			return nil, 0, err
		}
		items = append(items, entry)
	}
	if err := rows.Err(); err != nil {
		return nil, 0, err
	}
	return items, total, nil
}

func (r *extraCostRepository) Create(ctx context.Context, entry service.ExtraCostEntry) (*service.ExtraCostEntry, error) {
	if entry.IsActivityRewardCost() {
		return nil, service.ErrExtraCostAutomaticEntry
	}
	includeRedeemCode := entry.RedeemCodeID != nil
	query := `INSERT INTO extra_cost_entries
		(cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version)
		VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
		ON CONFLICT DO NOTHING
		RETURNING id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version`
	args := []any{entry.CostDate, entry.Amount, entry.Category, entry.Notes, entry.CreatedBy, entry.CreatedAt, entry.ReversalOf, nullableString(entry.IdempotencyKey), entry.RuleVersion}
	if includeRedeemCode {
		query = `INSERT INTO extra_cost_entries
			(cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, redeem_code_id)
			VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
			ON CONFLICT DO NOTHING
			RETURNING id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, redeem_code_id`
		args = append(args, entry.RedeemCodeID)
	}
	var result service.ExtraCostEntry
	var err error
	if includeRedeemCode {
		result, err = scanExtraCostRowWithRedeemCode(r.queryRowContext(ctx, query, args...))
	} else {
		result, err = scanExtraCostRow(r.queryRowContext(ctx, query, args...))
	}
	if err == nil {
		return &result, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	if entry.IdempotencyKey == "" && !includeRedeemCode {
		return nil, sql.ErrNoRows
	}
	var existing service.ExtraCostEntry
	if entry.IdempotencyKey == "" && includeRedeemCode {
		existing, err = scanExtraCostRowWithRedeemCode(r.queryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, redeem_code_id FROM extra_cost_entries WHERE redeem_code_id = $1`, *entry.RedeemCodeID))
	} else if includeRedeemCode {
		existing, err = scanExtraCostRowWithRedeemCode(r.queryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, redeem_code_id FROM extra_cost_entries WHERE idempotency_key = $1`, entry.IdempotencyKey))
	} else {
		existing, err = scanExtraCostRow(r.queryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version FROM extra_cost_entries WHERE idempotency_key = $1`, entry.IdempotencyKey))
	}
	if errors.Is(err, sql.ErrNoRows) && includeRedeemCode {
		existing, err = scanExtraCostRowWithRedeemCode(r.queryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, redeem_code_id FROM extra_cost_entries WHERE redeem_code_id = $1`, *entry.RedeemCodeID))
	}
	if err != nil {
		return nil, err
	}
	if existing.ReversalOf != nil {
		return nil, service.ErrExtraCostIdempotencyConflict
	}
	if !sameExtraCostCreateRequest(existing, entry) {
		return nil, service.ErrExtraCostIdempotencyConflict
	}
	return &existing, nil
}

func (r *extraCostRepository) GetByID(ctx context.Context, id int64) (*service.ExtraCostEntry, error) {
	entry, err := scanExtraCostRowOptions(r.queryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, activity_reward_id, related_user_id, activity_type, redeem_code_id FROM extra_cost_entries WHERE id = $1`, id), true, true)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, service.ErrExtraCostNotFound
	}
	if err != nil {
		return nil, err
	}
	return &entry, nil
}

func (r *extraCostRepository) Reverse(ctx context.Context, id int64, adjustment service.ExtraCostEntry) (*service.ExtraCostEntry, error) {
	if adjustment.IsActivityRewardCost() {
		return nil, service.ErrExtraCostAutomaticEntry
	}
	tx, err := r.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, err
	}
	defer tx.Rollback()
	var original service.ExtraCostEntry
	original, err = scanExtraCostRow(tx.QueryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version, activity_reward_id, related_user_id, activity_type FROM extra_cost_entries WHERE id = $1 FOR UPDATE`, id), true)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, service.ErrExtraCostNotFound
	}
	if err != nil {
		return nil, err
	}
	if original.IsActivityRewardCost() {
		return nil, service.ErrExtraCostAutomaticEntry
	}
	if adjustment.IdempotencyKey == "" {
		adjustment.IdempotencyKey = fmt.Sprintf("reverse:%d", id)
	}
	existing, err := scanExtraCostRow(tx.QueryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version FROM extra_cost_entries WHERE idempotency_key = $1`, adjustment.IdempotencyKey))
	if err == nil {
		if !sameExtraCostReversalRequest(existing, id, adjustment) {
			return nil, service.ErrExtraCostIdempotencyConflict
		}
		return &existing, nil
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	var existingID int64
	if err := tx.QueryRowContext(ctx, `SELECT id FROM extra_cost_entries WHERE reversal_of = $1 LIMIT 1`, id).Scan(&existingID); err == nil {
		return nil, service.ErrExtraCostAlreadyReversed
	} else if !errors.Is(err, sql.ErrNoRows) {
		return nil, err
	}
	entry, err := scanExtraCostRow(tx.QueryRowContext(ctx, `INSERT INTO extra_cost_entries
		(cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version)
		VALUES ($1, $2, 'adjustment', $3, $4, $5, $6, $7, $8)
		ON CONFLICT DO NOTHING
		RETURNING id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version`,
		adjustment.CostDate, -original.Amount, adjustment.Notes, adjustment.CreatedBy, adjustment.CreatedAt, id, adjustment.IdempotencyKey, service.ExtraCostRuleVersion))
	if errors.Is(err, sql.ErrNoRows) {
		entry, err = scanExtraCostRow(tx.QueryRowContext(ctx, `SELECT id, cost_date, amount, category, notes, created_by, created_at, reversal_of, idempotency_key, rule_version FROM extra_cost_entries WHERE idempotency_key = $1`, adjustment.IdempotencyKey))
	}
	if err != nil {
		return nil, err
	}
	if !sameExtraCostReversalRequest(entry, id, adjustment) {
		return nil, service.ErrExtraCostIdempotencyConflict
	}
	result, err := tx.ExecContext(ctx, `
INSERT INTO cost_ledger
    (user_id, category, amount, source_type, source_id, operation_id, status, effective_at, metadata, reversal_of)
VALUES (NULL, $1, $2, 'extra_cost_entry', $3, $4, 'posted', $5, '{}'::jsonb, $6)
ON CONFLICT (operation_id) DO UPDATE SET operation_id = EXCLUDED.operation_id
WHERE cost_ledger.category IS NOT DISTINCT FROM EXCLUDED.category
  AND cost_ledger.amount IS NOT DISTINCT FROM EXCLUDED.amount
  AND cost_ledger.source_type IS NOT DISTINCT FROM EXCLUDED.source_type
  AND cost_ledger.source_id IS NOT DISTINCT FROM EXCLUDED.source_id
  AND cost_ledger.status IS NOT DISTINCT FROM EXCLUDED.status
  AND cost_ledger.effective_at IS NOT DISTINCT FROM EXCLUDED.effective_at
  AND cost_ledger.reversal_of IS NOT DISTINCT FROM EXCLUDED.reversal_of`,
		entry.Category, entry.Amount, entry.ID, entry.IdempotencyKey, entry.CreatedAt, id)
	if err != nil {
		return nil, err
	}
	if affected, err := result.RowsAffected(); err != nil {
		return nil, err
	} else if affected == 0 {
		return nil, service.ErrExtraCostIdempotencyConflict
	}
	if err := tx.Commit(); err != nil {
		return nil, err
	}
	return &entry, nil
}

func sameExtraCostCreateRequest(existing, requested service.ExtraCostEntry) bool {
	return amountsEqualAtExtraCostScale(existing.Amount, requested.Amount) &&
		existing.Category == requested.Category &&
		existing.Notes == requested.Notes &&
		sameOptionalInt64(existing.CreatedBy, requested.CreatedBy) &&
		sameOptionalInt64(existing.RedeemCodeID, requested.RedeemCodeID)
}

func amountsEqualAtExtraCostScale(left, right float64) bool {
	const scale = 100_000_000.0
	return math.Round(left*scale) == math.Round(right*scale)
}

func sameExtraCostReversalRequest(existing service.ExtraCostEntry, originalID int64, requested service.ExtraCostEntry) bool {
	return existing.ReversalOf != nil && *existing.ReversalOf == originalID &&
		existing.Notes == requested.Notes &&
		sameOptionalInt64(existing.CreatedBy, requested.CreatedBy)
}

func sameOptionalInt64(left, right *int64) bool {
	if left == nil || right == nil {
		return left == nil && right == nil
	}
	return *left == *right
}

func (r *extraCostRepository) Sum(ctx context.Context, start, end *time.Time) (float64, error) {
	where := []string{"1=1"}
	args := make([]any, 0, 2)
	if start != nil {
		where = append(where, fmt.Sprintf("cost_date >= $%d", len(args)+1))
		args = append(args, start.Format("2006-01-02"))
	}
	if end != nil {
		where = append(where, fmt.Sprintf("cost_date < $%d", len(args)+1))
		args = append(args, end.Format("2006-01-02"))
	}
	var sum float64
	timing := usagestats.AdminTiming{Stage: "extra_cost_sum", Started: time.Now()}
	query := "SELECT COALESCE(SUM(amount), 0) FROM extra_cost_entries WHERE " + strings.Join(where, " AND ")
	err := withUsageStatsSQL(ctx, r.executor(ctx), func(q sqlExecutor) error {
		return scanSingleRow(ctx, q, query, args, &sum)
	})
	timing.RecordSingleRow(ctx, err)
	return sum, err
}

func (r *extraCostRepository) DailySums(ctx context.Context, start, end *time.Time) (map[string]float64, error) {
	where := []string{"1=1"}
	args := make([]any, 0, 2)
	if start != nil {
		where = append(where, fmt.Sprintf("cost_date >= $%d", len(args)+1))
		args = append(args, start.Format("2006-01-02"))
	}
	if end != nil {
		where = append(where, fmt.Sprintf("cost_date < $%d", len(args)+1))
		args = append(args, end.Format("2006-01-02"))
	}
	rows, err := r.executor(ctx).QueryContext(ctx, "SELECT cost_date::text, COALESCE(SUM(amount), 0) FROM extra_cost_entries WHERE "+strings.Join(where, " AND ")+" GROUP BY cost_date ORDER BY cost_date", args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := make(map[string]float64)
	for rows.Next() {
		var date string
		var amount float64
		if err := rows.Scan(&date, &amount); err != nil {
			return nil, err
		}
		result[date] = amount
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return result, nil
}

type extraCostScanner interface{ Scan(dest ...any) error }

// Manual writes keep their historical RETURNING projection; read paths append
// source fields to expose immutable activity associations to administrators.
func scanExtraCostRow(row extraCostScanner, includeSource ...bool) (service.ExtraCostEntry, error) {
	return scanExtraCostRowOptions(row, len(includeSource) > 0 && includeSource[0], false)
}

func scanExtraCostRowWithRedeemCode(row extraCostScanner) (service.ExtraCostEntry, error) {
	return scanExtraCostRowOptions(row, false, true)
}

func scanExtraCostRowOptions(row extraCostScanner, includeSource, includeRedeemCode bool) (service.ExtraCostEntry, error) {
	var e service.ExtraCostEntry
	var costDate extraCostDate
	var createdBy, reversalOf sql.NullInt64
	var createdAt sql.NullTime
	var idempotency, ruleVersion sql.NullString
	var rewardID, relatedUserID sql.NullInt64
	var activityType sql.NullString
	var redeemCodeID sql.NullInt64
	dest := []any{&e.ID, &costDate, &e.Amount, &e.Category, &e.Notes, &createdBy, &createdAt, &reversalOf, &idempotency, &ruleVersion}
	if includeSource {
		dest = append(dest, &rewardID, &relatedUserID, &activityType)
	}
	if includeRedeemCode {
		dest = append(dest, &redeemCodeID)
	}
	if err := row.Scan(dest...); err != nil {
		return e, err
	}
	e.CostDate = string(costDate)
	if createdBy.Valid {
		e.CreatedBy = &createdBy.Int64
	}
	if reversalOf.Valid {
		e.ReversalOf = &reversalOf.Int64
	}
	if createdAt.Valid {
		e.CreatedAt = createdAt.Time
	}
	if idempotency.Valid {
		e.IdempotencyKey = idempotency.String
	}
	e.RuleVersion = ruleVersion.String
	if redeemCodeID.Valid {
		e.RedeemCodeID = &redeemCodeID.Int64
	}
	if rewardID.Valid {
		e.ActivityRewardID = &rewardID.Int64
	}
	if relatedUserID.Valid {
		e.RelatedUserID = &relatedUserID.Int64
	}
	e.ActivityType = activityType.String
	return e, nil
}

type extraCostDate string

func (d *extraCostDate) Scan(value any) error {
	switch date := value.(type) {
	case time.Time:
		*d = extraCostDate(date.Format("2006-01-02"))
		return nil
	case string:
		return d.scanString(date)
	case []byte:
		return d.scanString(string(date))
	default:
		return fmt.Errorf("scan extra cost date: unsupported value type %T", value)
	}
}

func (d *extraCostDate) scanString(value string) error {
	value = strings.TrimSpace(value)
	for _, layout := range []string{"2006-01-02", time.RFC3339Nano} {
		parsed, err := time.Parse(layout, value)
		if err == nil {
			*d = extraCostDate(parsed.Format("2006-01-02"))
			return nil
		}
	}
	return fmt.Errorf("scan extra cost date: invalid date %q", value)
}

func nullableString(value string) any {
	if value == "" {
		return nil
	}
	return value
}
