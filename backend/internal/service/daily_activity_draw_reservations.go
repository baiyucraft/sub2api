package service

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
)

const activityDrawBatchSize = 50
const maxActivityDrawCount = 1<<31 - 1 // activity_draw_requests.count is INTEGER

var ErrActivityInvalidDraw = errors.New("invalid activity draw request")

// Active ranges reserve the oldest available credits. All new draws lock the
// user before allocating credits, so ranges cannot overlap other allocations.
const activeActivityRangeSQL = `SELECT 1 FROM activity_draw_requests r
WHERE r.user_id=c.user_id AND r.activity_type=c.activity_type
 AND r.settled_count < r.count AND c.credit_index BETWEEN r.first_credit_index AND r.last_credit_index`

func (s *DailyActivityService) drawReservedActivity(ctx context.Context, userID int64, typ string, count int, keyHash string, cfg DailyActivityConfig) ([]DailyActivityReward, error) {
	id, err := s.reserveActivityDraw(ctx, userID, typ, count, keyHash)
	if err != nil {
		return nil, err
	}
	return s.finishActivityDraw(ctx, userID, typ, id, count, cfg)
}

func lockActivityDrawUser(ctx context.Context, tx *sql.Tx, userID int64) error {
	var id int64
	return tx.QueryRowContext(ctx, `SELECT id FROM users WHERE id=$1 AND deleted_at IS NULL FOR NO KEY UPDATE`, userID).Scan(&id)
}

func (s *DailyActivityService) reserveActivityDraw(ctx context.Context, userID int64, typ string, count int, keyHash string) (int64, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback()
	if err = lockActivityDrawUser(ctx, tx, userID); err != nil {
		return 0, err
	}
	var id int64
	err = tx.QueryRowContext(ctx, `INSERT INTO activity_draw_requests(user_id,activity_type,idempotency_key_hash,count)
VALUES($1,$2,$3,$4) ON CONFLICT(user_id,activity_type,idempotency_key_hash) DO NOTHING RETURNING id`, userID, typ, keyHash, count).Scan(&id)
	if errors.Is(err, sql.ErrNoRows) {
		var existingCount int
		err = tx.QueryRowContext(ctx, `SELECT id,count FROM activity_draw_requests
WHERE user_id=$1 AND activity_type=$2 AND idempotency_key_hash=$3`, userID, typ, keyHash).Scan(&id, &existingCount)
		if err != nil {
			return 0, err
		}
		if existingCount != count {
			return 0, fmt.Errorf("%w: idempotency key was already used with a different draw count", ErrActivityInvalidDraw)
		}
	} else if err != nil {
		return 0, err
	} else {
		// Reserve a range after the last active range. Credits are issued in
		// ascending order and draws always consume the oldest available ones.
		var first, last sql.NullInt64
		var available int64
		err = tx.QueryRowContext(ctx, `SELECT MIN(credit_index),MAX(credit_index),COUNT(*) FROM (
 SELECT credit_index FROM activity_draw_credits
 WHERE user_id=$1 AND activity_type=$2 AND consumed_at IS NULL
 AND credit_index > COALESCE((SELECT MAX(last_credit_index) FROM activity_draw_requests
 WHERE user_id=$1 AND activity_type=$2 AND settled_count<count),-1)
 ORDER BY credit_index LIMIT $3) credits`, userID, typ, count).Scan(&first, &last, &available)
		if err != nil {
			return 0, err
		}
		if available != int64(count) || !first.Valid || !last.Valid {
			return 0, ErrActivityNoCredit
		}
		if _, err = tx.ExecContext(ctx, `UPDATE activity_draw_requests SET first_credit_index=$1,last_credit_index=$2,settled_count=0 WHERE id=$3`, first.Int64, last.Int64, id); err != nil {
			return 0, err
		}
	}
	if err = tx.Commit(); err != nil {
		return 0, err
	}
	return id, nil
}

func (s *DailyActivityService) finishActivityDraw(ctx context.Context, userID int64, typ string, requestID int64, count int, cfg DailyActivityConfig) ([]DailyActivityReward, error) {
	for {
		done, err := s.settleActivityDrawBatch(ctx, userID, typ, requestID, count, cfg)
		if err != nil {
			return nil, err
		}
		if done {
			break
		}
	}
	return s.activityDrawRequestRewards(ctx, userID, requestID, count)
}

// ResumeActivityDraw recovers an interrupted request using its owner-scoped ID.
func (s *DailyActivityService) ResumeActivityDraw(ctx context.Context, userID, requestID int64) ([]DailyActivityReward, error) {
	cfg := s.config(ctx)
	if !cfg.Enabled {
		return nil, ErrActivityDisabled
	}
	var typ string
	var count int
	err := s.db.QueryRowContext(ctx, `SELECT activity_type,count FROM activity_draw_requests WHERE id=$1 AND user_id=$2 AND settled_count IS NOT NULL`, requestID, userID).Scan(&typ, &count)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("%w: draw request not found", ErrActivityInvalidDraw)
	}
	if err != nil {
		return nil, err
	}
	return s.finishActivityDraw(ctx, userID, typ, requestID, count, cfg)
}

func (s *DailyActivityService) pendingActivityDraws(ctx context.Context, userID int64) ([]ActivityPendingDraw, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT id,activity_type,count FROM activity_draw_requests
WHERE user_id=$1 AND settled_count<count ORDER BY id`, userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var pending []ActivityPendingDraw
	for rows.Next() {
		var item ActivityPendingDraw
		if err = rows.Scan(&item.ID, &item.Type, &item.Count); err != nil {
			return nil, err
		}
		pending = append(pending, item)
	}
	return pending, rows.Err()
}

func (s *DailyActivityService) settleActivityDrawBatch(ctx context.Context, userID int64, typ string, requestID int64, count int, cfg DailyActivityConfig) (bool, error) {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer tx.Rollback()
	// Use the same lock order as allocation and ordinary draws.
	if err = lockActivityDrawUser(ctx, tx, userID); err != nil {
		return false, err
	}
	var first, last int64
	var settled, requested int
	err = tx.QueryRowContext(ctx, `SELECT first_credit_index,last_credit_index,settled_count,count FROM activity_draw_requests
WHERE id=$1 AND user_id=$2 AND activity_type=$3 FOR UPDATE`, requestID, userID, typ).Scan(&first, &last, &settled, &requested)
	if err != nil {
		return false, err
	}
	if requested != count || settled < 0 || settled > count {
		return false, errors.New("invalid activity draw progress")
	}
	if settled == count {
		return true, nil
	}
	n := min(activityDrawBatchSize, count-settled)
	rows, err := tx.QueryContext(ctx, `SELECT id FROM activity_draw_credits
WHERE user_id=$1 AND activity_type=$2 AND credit_index BETWEEN $3 AND $4 AND consumed_at IS NULL
ORDER BY credit_index LIMIT $5 FOR UPDATE`, userID, typ, first, last, n)
	if err != nil {
		return false, err
	}
	var ids []int64
	for rows.Next() {
		var id int64
		if err = rows.Scan(&id); err != nil {
			rows.Close()
			return false, err
		}
		ids = append(ids, id)
	}
	if err = rows.Err(); err != nil {
		rows.Close()
		return false, err
	}
	if err = rows.Close(); err != nil {
		return false, err
	}
	if len(ids) != n {
		return false, errors.New("reserved activity draw credits unavailable")
	}
	if _, err = awardActivityDrawBatch(ctx, tx, userID, typ, cfg, ids, requestID, true, s.walletLedgerWriter); err != nil {
		return false, err
	}
	if _, err = tx.ExecContext(ctx, `UPDATE activity_draw_requests SET settled_count=$1 WHERE id=$2`, settled+n, requestID); err != nil {
		return false, err
	}
	if err = tx.Commit(); err != nil {
		return false, err
	}
	s.invalidateRewardCaches(ctx, userID)
	return settled+n == count, nil
}

func (s *DailyActivityService) activityDrawRequestRewards(ctx context.Context, userID, requestID int64, count int) ([]DailyActivityReward, error) {
	rows, err := s.db.QueryContext(ctx, `SELECT id,activity_type,amount,period_date::text,source,created_at FROM activity_reward_records
WHERE user_id=$1 AND metadata->>'draw_request_id'=$2 ORDER BY id`, userID, fmt.Sprint(requestID))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var rewards []DailyActivityReward
	for rows.Next() {
		var reward DailyActivityReward
		var period sql.NullString
		if err = rows.Scan(&reward.ID, &reward.ActivityType, &reward.Amount, &period, &reward.Source, &reward.CreatedAt); err != nil {
			return nil, err
		}
		if period.Valid {
			reward.PeriodDate = &period.String
		}
		rewards = append(rewards, reward)
	}
	if err = rows.Err(); err != nil {
		return nil, err
	}
	if len(rewards) != count {
		return nil, errors.New("idempotent draw result is unavailable")
	}
	return rewards, nil
}
