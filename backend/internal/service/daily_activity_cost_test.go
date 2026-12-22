//go:build unit

package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/stretchr/testify/require"
)

const activityTestReward = 0.50

var activityTestAwardTime = time.Date(2026, 10, 7, 4, 0, 0, 0, time.UTC)

func fixedActivityRewardConfig() DailyActivityConfig {
	cfg := DefaultDailyActivityConfig()
	cfg.DailyGiftMinReward, cfg.DailyGiftMaxReward = activityTestReward, activityTestReward
	cfg.RechargeDrawMinReward, cfg.RechargeDrawMaxReward = activityTestReward, activityTestReward
	cfg.ConsumptionDrawMinReward, cfg.ConsumptionDrawMaxReward = activityTestReward, activityTestReward
	cfg.InviteDrawMinReward, cfg.InviteDrawMaxReward = activityTestReward, activityTestReward
	return cfg
}

func newActivityAccountingTestService(t *testing.T, db *sql.DB) *DailyActivityService {
	t.Helper()
	data, err := json.Marshal(fixedActivityRewardConfig())
	require.NoError(t, err)
	settings := NewSettingService(&routingSettingRepo{values: map[string]string{SettingKeyDailyActivityConfig: string(data)}}, &config.Config{})
	svc := NewDailyActivityService(db, settings)
	svc.SetWalletLedgerWriter(activityTestLedgerWriter{})
	return svc
}

// The stub writes through the supplied transaction so out-of-transaction and
// non-SQL calls cannot satisfy the ordered accounting expectations.
type activityTestLedgerWriter struct{}

func (activityTestLedgerWriter) Write(context.Context, WalletLedgerEntry) error {
	return errors.New("activity wallet write requires the reward transaction")
}

func (activityTestLedgerWriter) WriteCost(context.Context, CostLedgerEntry) error {
	return errors.New("activity cost write requires the reward transaction")
}

func (activityTestLedgerWriter) WriteSQL(ctx context.Context, tx *sql.Tx, entry WalletLedgerEntry) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO wallet_ledger
(user_id,event_kind,direction,amount,effective_at,source_type,source_id,operation_id,actor_type,actor_id,reason,balance_before,balance_after)
VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)`, entry.UserID, entry.EventKind, entry.Direction,
		entry.Amount, entry.EffectiveAt, entry.SourceType, entry.SourceID, entry.OperationID,
		entry.ActorType, entry.ActorID, entry.Reason, entry.BalanceBefore, entry.BalanceAfter)
	return err
}

func (activityTestLedgerWriter) WriteCostSQL(ctx context.Context, tx *sql.Tx, entry CostLedgerEntry) error {
	_, err := tx.ExecContext(ctx, `INSERT INTO cost_ledger
(user_id,category,amount,source_type,source_id,operation_id,effective_at,reversal_of)
VALUES($1,$2,$3,$4,$5,$6,$7,$8)`, entry.UserID, entry.Category, entry.Amount, entry.SourceType,
		entry.SourceID, entry.OperationID, entry.EffectiveAt, entry.ReversalOf)
	return err
}

func expectActivityBalanceCredit(mock sqlmock.Sqlmock) *sqlmock.ExpectedQuery {
	return mock.ExpectQuery(regexp.QuoteMeta(`UPDATE users SET balance=balance+$1,updated_at=NOW()
WHERE id=$2 AND deleted_at IS NULL
RETURNING balance-$1,balance`)).WithArgs(activityTestReward, int64(7))
}

func expectActivityWalletCredit(mock sqlmock.Sqlmock, rewardID int64, before float64, at time.Time) {
	after := before + activityTestReward
	expectActivityBalanceCredit(mock).WillReturnRows(sqlmock.NewRows([]string{"balance_before", "balance_after"}).AddRow(before, after))
	mock.ExpectQuery(regexp.QuoteMeta(`SELECT created_at FROM activity_reward_records WHERE id=$1 AND user_id=$2 AND status='credited'`)).
		WithArgs(rewardID, int64(7)).WillReturnRows(sqlmock.NewRows([]string{"created_at"}).AddRow(at))
	mock.ExpectExec("INSERT INTO wallet_ledger").WithArgs(int64(7), "activity_reward", "credit", activityTestReward, at,
		"activity_reward", rewardID, fmt.Sprintf("activity-reward:%d", rewardID), "system", nil, "活动奖励", before, after).
		WillReturnResult(sqlmock.NewResult(0, 1))
}

func expectActivityCostProjection(mock sqlmock.Sqlmock, rewardID int64, at time.Time) *sqlmock.ExpectedExec {
	mock.ExpectQuery(regexp.QuoteMeta(`SELECT amount, created_at FROM activity_reward_records WHERE id=$1 AND user_id=$2 AND status='credited'`)).
		WithArgs(rewardID, int64(7)).WillReturnRows(sqlmock.NewRows([]string{"amount", "created_at"}).AddRow(activityTestReward, at))
	return mock.ExpectExec("INSERT INTO cost_ledger").WithArgs(int64(7), ExtraCostCategoryActivityReward, activityTestReward,
		"activity_reward", rewardID, fmt.Sprintf("activity-reward:%d", rewardID), at, nil)
}

// TestDailyActivityGiftCostFailureRollsBackAward verifies the monetary ledger
// cannot commit a credited gift when its cost entry failed.
func TestDailyActivityGiftCostFailureRollsBackAward(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	caches := &activityCostBalanceCache{}
	svc.SetBillingCache(caches)
	costInvalidations := 0
	svc.SetCostCacheInvalidators(func() { costInvalidations++ })
	mock.ExpectBegin()
	mock.ExpectQuery("SELECT COALESCE\\(SUM\\(amount\\),0\\)").WillReturnRows(sqlmock.NewRows([]string{"amount"}).AddRow(20))
	mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81))
	expectActivityWalletCredit(mock, 81, 20, activityTestAwardTime)
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(int64(81)).
		WillReturnRows(rewardCostRows(81, activityDailyGift, activityTestAwardTime))
	costErr := errors.New("cost write unavailable")
	mock.ExpectQuery("INSERT INTO extra_cost_entries").WithArgs(int64(81), int64(7)).WillReturnError(costErr)
	mock.ExpectRollback()
	reward, err := svc.OpenDailyGift(context.Background(), 7, "", activityTestAwardTime)
	require.ErrorIs(t, err, costErr)
	require.Nil(t, reward)
	require.Zero(t, caches.calls)
	require.Zero(t, costInvalidations)
	require.NoError(t, mock.ExpectationsWereMet())
}

type activityCostBalanceCache struct{ calls int }

func (c *activityCostBalanceCache) InvalidateUserBalance(context.Context, int64) error {
	c.calls++
	return nil
}

func rewardCostRows(id int64, typ string, createdAt time.Time) *sqlmock.Rows {
	return sqlmock.NewRows([]string{"id", "activity_type", "amount", "period_date", "source", "created_at"}).AddRow(id, typ, activityTestReward, nil, typ, createdAt)
}

func expectCostCreditSync(mock sqlmock.Sqlmock) {
	mock.ExpectBegin()
	mock.ExpectQuery("(?s)SELECT COALESCE\\(SUM\\(FLOOR\\(daily.amount / \\$4\\)\\)").WillReturnRows(sqlmock.NewRows([]string{"credits"}).AddRow(0))
	mock.ExpectQuery("SELECT aff_rebate_rate_percent IS NOT NULL").WillReturnRows(sqlmock.NewRows([]string{"exclusive"}).AddRow(true))
	mock.ExpectQuery("SELECT id FROM users WHERE id=\\$1 FOR NO KEY UPDATE").WithArgs(int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(7))
	mock.ExpectQuery("(?s)SUM\\(GREATEST\\(actual_cost, 0\\)\\)").WillReturnRows(sqlmock.NewRows([]string{"credits", "floors"}).AddRow(0, "[]"))
	for _, typ := range []string{activityRechargeDraw, activitySpendDraw} {
		mock.ExpectQuery("SELECT COUNT\\(\\*\\), COALESCE\\(MAX\\(credit_index\\)\\+1,0\\)").WithArgs(int64(7), typ).WillReturnRows(sqlmock.NewRows([]string{"count", "next"}).AddRow(0, 0))
	}
	mock.ExpectCommit()
}

func TestDailyActivityGiftCostCommitsAndInvalidatesCaches(t *testing.T) {
	for _, replay := range []bool{false, true} {
		t.Run(fmt.Sprint(replay), func(t *testing.T) {
			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			defer db.Close()
			svc := newActivityAccountingTestService(t, db)
			cache := &activityCostBalanceCache{}
			svc.SetBillingCache(cache)
			invalidations := 0
			svc.SetCostCacheInvalidators(func() { require.NoError(t, mock.ExpectationsWereMet()); invalidations++ }, nil)
			mock.ExpectBegin()
			mock.ExpectQuery("SELECT COALESCE\\(SUM\\(amount\\),0\\)").WillReturnRows(sqlmock.NewRows([]string{"amount"}).AddRow(20))
			if replay {
				mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").
					WithArgs(int64(7), *hashActivityKey("gift-key")).WillReturnRows(rewardCostRows(81, activityDailyGift, activityTestAwardTime))
			} else {
				mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WillReturnError(sql.ErrNoRows)
				mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81))
				expectActivityWalletCredit(mock, 81, 20, activityTestAwardTime)
				mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(int64(81)).
					WillReturnRows(rewardCostRows(81, activityDailyGift, activityTestAwardTime))
			}
			mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(int64(81), int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900))
			expectActivityCostProjection(mock, 81, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
			mock.ExpectCommit()
			reward, err := svc.OpenDailyGift(context.Background(), 7, "gift-key", activityTestAwardTime)
			require.NoError(t, err)
			require.Equal(t, int64(81), reward.ID)
			require.Equal(t, activityTestReward, reward.Amount)
			require.Equal(t, 1, invalidations)
			require.Equal(t, 1, cache.calls)
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}

func TestDailyActivityDrawCostsShareTransactionForEveryType(t *testing.T) {
	for _, typ := range []string{activityRechargeDraw, activitySpendDraw, activityInviteDraw} {
		for _, failSecondCost := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/fail=%t", typ, failSecondCost), func(t *testing.T) {
				db, mock, err := sqlmock.New()
				require.NoError(t, err)
				defer db.Close()
				svc := newActivityAccountingTestService(t, db)
				cache := &activityCostBalanceCache{}
				svc.SetBillingCache(cache)
				invalidations := 0
				svc.SetCostCacheInvalidators(func() { require.NoError(t, mock.ExpectationsWereMet()); invalidations++ })
				expectCostCreditSync(mock)
				mock.ExpectBegin()
				expectActivityDrawUserLock(mock)
				mock.ExpectQuery("SELECT id FROM activity_draw_credits").WithArgs(int64(7), typ, 2).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(101).AddRow(102))
				costErr := errors.New("second cost unavailable")
				for i := int64(0); i < 2; i++ {
					mock.ExpectQuery("INSERT INTO activity_reward_records").
						WithArgs(int64(7), typ, activityTestReward, typ, activityRuleVersion, `{}`).
						WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81 + i))
					mock.ExpectExec("UPDATE activity_draw_credits SET consumed_at").WithArgs(101 + i).WillReturnResult(sqlmock.NewResult(0, 1))
					mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(81 + i).
						WillReturnRows(rewardCostRows(81+i, typ, activityTestAwardTime))
					cost := mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(81+i, int64(7))
					if failSecondCost && i == 1 {
						cost.WillReturnError(costErr)
					} else {
						cost.WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900 + i))
						expectActivityCostProjection(mock, 81+i, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
						expectActivityWalletCredit(mock, 81+i, 20+float64(i)*activityTestReward, activityTestAwardTime)
					}
				}
				if failSecondCost {
					mock.ExpectRollback()
				} else {
					mock.ExpectCommit()
				}
				rewards, err := svc.Draw(context.Background(), 7, typ, 2, "", time.Date(2026, 10, 7, 4, 0, 0, 0, time.UTC))
				if failSecondCost {
					require.ErrorIs(t, err, costErr)
					require.Nil(t, rewards)
					require.Zero(t, invalidations)
					require.Zero(t, cache.calls)
				} else {
					require.NoError(t, err)
					require.Len(t, rewards, 2)
					require.Equal(t, int64(81), rewards[0].ID)
					require.Equal(t, int64(82), rewards[1].ID)
					require.Equal(t, 1, invalidations)
					require.Equal(t, 1, cache.calls)
				}
				require.NoError(t, mock.ExpectationsWereMet())
			})
		}
	}
}

func TestActivityRewardCostRejectsConflictingOrUncreditedSource(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	mock.ExpectBegin()
	mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(int64(81), int64(7)).WillReturnError(sql.ErrNoRows)
	mock.ExpectRollback()
	tx, err := db.Begin()
	require.NoError(t, err)
	require.ErrorIs(t, recordActivityRewardCost(context.Background(), tx, 81, 7), ErrExtraCostIdempotencyConflict)
	require.NoError(t, tx.Rollback())
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestActivityRewardCostUsesAuthoritativeNumericAndShanghaiOccurrenceDate(t *testing.T) {
	require.Contains(t, activityRewardCostSQL, "SELECT (r.created_at AT TIME ZONE 'Asia/Shanghai')::date, r.amount")
	require.Contains(t, activityRewardCostSQL, "r.status = 'credited'")
	require.Contains(t, activityRewardCostSQL, "NULL, r.created_at, NULL")
	require.NotContains(t, activityRewardCostSQL, "period_date")
}

func TestActivityRewardCostsBackfillReportsInsertedCount(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	mock.ExpectQuery(regexp.QuoteMeta(`SELECT backfill_activity_reward_costs()`)).WillReturnRows(sqlmock.NewRows([]string{"count"}).AddRow(3))
	count, err := BackfillActivityRewardCosts(context.Background(), db)
	require.NoError(t, err)
	require.Equal(t, int64(3), count)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityGiftMissingBalanceRecipientRollsBack(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	mock.ExpectBegin()
	mock.ExpectQuery("SELECT COALESCE\\(SUM\\(amount\\),0\\)").WillReturnRows(sqlmock.NewRows([]string{"amount"}).AddRow(20))
	mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81))
	expectActivityBalanceCredit(mock).WillReturnRows(sqlmock.NewRows([]string{"balance_before", "balance_after"}))
	mock.ExpectRollback()
	_, err = svc.OpenDailyGift(context.Background(), 7, "", time.Now())
	require.ErrorIs(t, err, ErrUserNotFound)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityDrawMissingBalanceRecipientRollsBack(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	cache := &activityCostBalanceCache{}
	svc.SetBillingCache(cache)
	invalidations := 0
	svc.SetCostCacheInvalidators(func() { invalidations++ })
	expectCostCreditSync(mock)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("SELECT id FROM activity_draw_credits").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(101))
	mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81))
	mock.ExpectExec("UPDATE activity_draw_credits SET consumed_at").WillReturnResult(sqlmock.NewResult(0, 1))
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(int64(81)).
		WillReturnRows(rewardCostRows(81, activityRechargeDraw, activityTestAwardTime))
	mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(int64(81), int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900))
	expectActivityCostProjection(mock, 81, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
	expectActivityBalanceCredit(mock).WillReturnRows(sqlmock.NewRows([]string{"balance_before", "balance_after"}))
	mock.ExpectRollback()
	_, err = svc.Draw(context.Background(), 7, activityRechargeDraw, 1, "", time.Now())
	require.ErrorIs(t, err, ErrUserNotFound)
	require.Zero(t, cache.calls)
	require.Zero(t, invalidations)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityDrawReplayValidatesCostsWithoutConsumingAgain(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	expectCostCreditSync(mock)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("INSERT INTO activity_draw_requests").WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery("SELECT id,count FROM activity_draw_requests").WillReturnRows(sqlmock.NewRows([]string{"id", "count"}).AddRow(53, 2))
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at FROM activity_reward_records").
		WithArgs(int64(7), "53").
		WillReturnRows(rewardCostRows(81, activityRechargeDraw, activityTestAwardTime).
			AddRow(82, activityRechargeDraw, activityTestReward, nil, activityRechargeDraw, activityTestAwardTime))
	for _, rewardID := range []int64{81, 82} {
		mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(rewardID, int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900 + rewardID))
		expectActivityCostProjection(mock, rewardID, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
	}
	mock.ExpectCommit()
	rewards, err := svc.Draw(context.Background(), 7, activityRechargeDraw, 2, "replay", time.Now())
	require.NoError(t, err)
	require.Len(t, rewards, 2)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityGiftCommitFailureDoesNotInvalidateCaches(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	cache := &activityCostBalanceCache{}
	svc.SetBillingCache(cache)
	invalidations := 0
	svc.SetCostCacheInvalidators(func() { invalidations++ })
	mock.ExpectBegin()
	mock.ExpectQuery("SELECT COALESCE\\(SUM\\(amount\\),0\\)").WillReturnRows(sqlmock.NewRows([]string{"amount"}).AddRow(20))
	mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(81))
	expectActivityWalletCredit(mock, 81, 20, activityTestAwardTime)
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(int64(81)).
		WillReturnRows(rewardCostRows(81, activityDailyGift, activityTestAwardTime))
	mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900))
	expectActivityCostProjection(mock, 81, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
	commitErr := errors.New("commit unavailable")
	mock.ExpectCommit().WillReturnError(commitErr)
	_, err = svc.OpenDailyGift(context.Background(), 7, "", time.Now())
	require.ErrorIs(t, err, commitErr)
	require.Zero(t, cache.calls)
	require.Zero(t, invalidations)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityDrawCreditCursorFailureRollsBack(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := NewDailyActivityService(db, nil)
	expectCostCreditSync(mock)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	cursorErr := errors.New("credit cursor unavailable")
	mock.ExpectQuery("SELECT id FROM activity_draw_credits").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(101).AddRow(102).RowError(1, cursorErr))
	mock.ExpectRollback()
	_, err = svc.Draw(context.Background(), 7, activityRechargeDraw, 2, "", time.Now())
	require.ErrorIs(t, err, cursorErr)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityGiftConcurrentIdempotencyRaceReplaysWinner(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := newActivityAccountingTestService(t, db)
	mock.ExpectBegin()
	mock.ExpectQuery("SELECT COALESCE\\(SUM\\(amount\\),0\\)").WillReturnRows(sqlmock.NewRows([]string{"amount"}).AddRow(20))
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").WithArgs(int64(7), *hashActivityKey("race-winner")).
		WillReturnRows(rewardCostRows(81, activityDailyGift, activityTestAwardTime))
	mock.ExpectQuery(regexp.QuoteMeta(activityRewardCostSQL)).WithArgs(int64(81), int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(900))
	expectActivityCostProjection(mock, 81, activityTestAwardTime).WillReturnResult(sqlmock.NewResult(0, 1))
	mock.ExpectCommit()
	reward, err := svc.OpenDailyGift(context.Background(), 7, "race-winner", time.Now())
	require.NoError(t, err)
	require.Equal(t, int64(81), reward.ID)
	require.NoError(t, mock.ExpectationsWereMet())
}
