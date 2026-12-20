package service

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"math"
)

func awardActivityDrawBatch(ctx context.Context, tx *sql.Tx, userID int64, activityType string, cfg DailyActivityConfig, ids []int64, requestID int64, hasKey bool, walletLedgerWriter WalletLedgerWriter) ([]DailyActivityReward, error) {
	count := len(ids)
	var err error
	results := make([]DailyActivityReward, 0, count)
	for i := 0; i < count; i++ {
		var minC, maxC int64
		source := activityType
		switch activityType {
		case activityInviteDraw:
			minC, maxC = int64(math.Round(cfg.InviteDrawMinReward*100)), int64(math.Round(cfg.InviteDrawMaxReward*100))
		case activityRechargeDraw:
			minC, maxC = int64(math.Round(cfg.RechargeDrawMinReward*100)), int64(math.Round(cfg.RechargeDrawMaxReward*100))
		default:
			minC, maxC = int64(math.Round(cfg.ConsumptionDrawMinReward*100)), int64(math.Round(cfg.ConsumptionDrawMaxReward*100))
		}
		cents, e := randomCents(minC, maxC)
		if e != nil {
			return nil, e
		}
		var rewardID int64
		metadata := `{}`
		if hasKey {
			metadata = fmt.Sprintf(`{"draw_request_id":%d}`, requestID)
		}
		if err = tx.QueryRowContext(ctx, `INSERT INTO activity_reward_records(user_id,activity_type,amount,source,idempotency_key_hash,rule_version,metadata) VALUES($1,$2,$3,$4,NULL,$5,$6::jsonb) RETURNING id`, userID, activityType, float64(cents)/100, source, activityRuleVersion, metadata).Scan(&rewardID); err != nil {
			return nil, err
		}
		result, updateErr := tx.ExecContext(ctx, `UPDATE activity_draw_credits SET consumed_at=NOW() WHERE id=$1 AND consumed_at IS NULL`, ids[i])
		if updateErr != nil {
			return nil, updateErr
		}
		n, updateErr := result.RowsAffected()
		if updateErr != nil {
			return nil, updateErr
		}
		if n != 1 {
			return nil, errors.New("activity draw credit was not consumed")
		}
		var reward DailyActivityReward
		if err = tx.QueryRowContext(ctx, `SELECT id,activity_type,amount,period_date::text,source,created_at FROM activity_reward_records WHERE id=$1`, rewardID).Scan(&reward.ID, &reward.ActivityType, &reward.Amount, &sql.NullString{}, &reward.Source, &reward.CreatedAt); err != nil {
			return nil, err
		}
		if err = recordActivityRewardCost(ctx, tx, reward.ID, userID, walletLedgerWriter); err != nil {
			return nil, err
		}
		if err = creditActivityRewardBalance(ctx, tx, userID, reward.Amount, reward.ID, walletLedgerWriter); err != nil {
			return nil, err
		}
		results = append(results, reward)
	}
	return results, nil
}
