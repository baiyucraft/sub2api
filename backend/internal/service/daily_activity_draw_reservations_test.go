//go:build unit

package service

import (
	"context"
	"database/sql"
	"fmt"
	"testing"
	"time"

	"github.com/DATA-DOG/go-sqlmock"
	"github.com/stretchr/testify/require"
)

func expectActivityDrawUserLock(mock sqlmock.Sqlmock) {
	mock.ExpectQuery("SELECT id FROM users WHERE id=.+FOR NO KEY UPDATE").
		WithArgs(int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(7))
}

func expectActivityRange(mock sqlmock.Sqlmock, available int) {
	mock.ExpectQuery("SELECT MIN\\(credit_index\\),MAX\\(credit_index\\),COUNT").
		WillReturnRows(sqlmock.NewRows([]string{"min", "max", "count"}).AddRow(1, available, available))
}

func expectActivityRangeLock(mock sqlmock.Sqlmock, count, settled int) {
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("SELECT first_credit_index,last_credit_index,settled_count,count").
		WillReturnRows(sqlmock.NewRows([]string{"first", "last", "settled", "count"}).AddRow(1, count, settled, count))
}

func expectDrawAwards(mock sqlmock.Sqlmock, start, count int, typ string) {
	for i := 0; i < count; i++ {
		id := start + i
		mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(id))
		mock.ExpectExec("UPDATE activity_draw_credits SET consumed_at").WillReturnResult(sqlmock.NewResult(0, 1))
		mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at").
			WillReturnRows(rewardCostRows(int64(id), typ, time.Now()))
		mock.ExpectQuery("INSERT INTO extra_cost_entries").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(id))
	}
	mock.ExpectExec("UPDATE users SET balance").WillReturnResult(sqlmock.NewResult(0, 1))
}

func TestDailyActivityDrawBatchBoundaries(t *testing.T) {
	for _, count := range []int{1, 50, 51, 101} {
		t.Run(fmt.Sprint(count), func(t *testing.T) {
			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			defer db.Close()
			svc := NewDailyActivityService(db, nil)
			expectCostCreditSync(mock)
			mock.ExpectBegin()
			expectActivityDrawUserLock(mock)
			mock.ExpectQuery("INSERT INTO activity_draw_requests").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(53))
			if count <= activityDrawBatchSize {
				credits := sqlmock.NewRows([]string{"id"})
				for i := 0; i < count; i++ {
					credits.AddRow(i + 1)
				}
				mock.ExpectQuery("SELECT id FROM activity_draw_credits").WillReturnRows(credits)
				expectDrawAwards(mock, 1, count, activitySpendDraw)
				mock.ExpectCommit()
			} else {
				expectActivityRange(mock, count)
				mock.ExpectExec("UPDATE activity_draw_requests SET first_credit_index").WillReturnResult(sqlmock.NewResult(0, 1))
				mock.ExpectCommit()
				for start := 0; start < count; start += activityDrawBatchSize {
					n := min(activityDrawBatchSize, count-start)
					expectActivityRangeLock(mock, count, start)
					credits := sqlmock.NewRows([]string{"id"})
					for i := 0; i < n; i++ {
						credits.AddRow(start + i + 1)
					}
					mock.ExpectQuery("SELECT id FROM activity_draw_credits").WillReturnRows(credits)
					expectDrawAwards(mock, start+1, n, activitySpendDraw)
					mock.ExpectExec("UPDATE activity_draw_requests SET settled_count").WillReturnResult(sqlmock.NewResult(0, 1))
					mock.ExpectCommit()
				}
				all := sqlmock.NewRows([]string{"id", "activity_type", "amount", "period_date", "source", "created_at"})
				for i := 0; i < count; i++ {
					all.AddRow(i+1, activitySpendDraw, 0.5, nil, activitySpendDraw, time.Now())
				}
				mock.ExpectQuery("SELECT id,activity_type,amount,period_date::text,source,created_at FROM activity_reward_records").WillReturnRows(all)
			}
			rewards, err := svc.Draw(context.Background(), 7, "consumption", count, "test-key", time.Now())
			require.NoError(t, err)
			require.Len(t, rewards, count)
			require.Equal(t, activitySpendDraw, rewards[0].ActivityType)
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}

func TestDailyActivityDrawReservationInsufficientAndReplay(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := NewDailyActivityService(db, nil)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("INSERT INTO activity_draw_requests").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(53))
	expectActivityRange(mock, 50)
	mock.ExpectRollback()
	_, err = svc.reserveActivityDraw(context.Background(), 7, activitySpendDraw, 51, "hash")
	require.ErrorIs(t, err, ErrActivityNoCredit)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("INSERT INTO activity_draw_requests").WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery("SELECT id,count FROM activity_draw_requests").WillReturnRows(sqlmock.NewRows([]string{"id", "count"}).AddRow(53, 51))
	mock.ExpectCommit()
	id, err := svc.reserveActivityDraw(context.Background(), 7, activitySpendDraw, 51, "hash")
	require.NoError(t, err)
	require.EqualValues(t, 53, id)
	mock.ExpectBegin()
	expectActivityDrawUserLock(mock)
	mock.ExpectQuery("INSERT INTO activity_draw_requests").WillReturnError(sql.ErrNoRows)
	mock.ExpectQuery("SELECT id,count FROM activity_draw_requests").WillReturnRows(sqlmock.NewRows([]string{"id", "count"}).AddRow(53, 51))
	mock.ExpectRollback()
	_, err = svc.reserveActivityDraw(context.Background(), 7, activitySpendDraw, 52, "hash")
	require.ErrorIs(t, err, ErrActivityInvalidDraw)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestDailyActivityDrawInvalidParameters(t *testing.T) {
	svc := NewDailyActivityService(nil, nil)
	for _, tc := range []struct {
		typ   string
		count int
		key   string
	}{
		{"consumption", 0, "key"}, {"consumption", -1, "key"}, {"invalid", 1, "key"},
		{"consumption", 51, ""}, {"consumption", maxActivityDrawCount + 1, "key"},
	} {
		_, err := svc.Draw(context.Background(), 7, tc.typ, tc.count, tc.key, time.Now())
		require.ErrorIs(t, err, ErrActivityInvalidDraw)
	}
}

func TestDailyActivityReservedBatchFailureAndRetry(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	svc := NewDailyActivityService(db, nil)
	for _, fail := range []bool{true, false} {
		expectActivityRangeLock(mock, 51, 50)
		mock.ExpectQuery("SELECT id FROM activity_draw_credits").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(51))
		if fail {
			mock.ExpectQuery("INSERT INTO activity_reward_records").WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(51))
			mock.ExpectExec("UPDATE activity_draw_credits SET consumed_at").WillReturnResult(sqlmock.NewResult(0, 0))
			mock.ExpectRollback()
		} else {
			expectDrawAwards(mock, 51, 1, activitySpendDraw)
			mock.ExpectExec("UPDATE activity_draw_requests SET settled_count").WillReturnResult(sqlmock.NewResult(0, 1))
			mock.ExpectCommit()
		}
		done, err := svc.settleActivityDrawBatch(context.Background(), 7, activitySpendDraw, 53, 51, DefaultDailyActivityConfig())
		if fail {
			require.Error(t, err)
			require.False(t, done)
		} else {
			require.NoError(t, err)
			require.True(t, done)
		}
	}
	require.NoError(t, mock.ExpectationsWereMet())
}
