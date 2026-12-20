package repository

import (
	"context"
	"errors"
	"testing"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/DATA-DOG/go-sqlmock"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
)

func TestAdaptiveGroupPolicyReadNullableJSONBoolean(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	r := &groupSchedulingProtectionPolicyRepository{db: db}
	rows := sqlmock.NewRows([]string{"id", "name", "platform", "mode", "seconds", "samples", "ttft_at", "cache", "threshold", "recovery", "requests", "priority", "updated", "low_rate_first"})
	for i, value := range []any{nil, "false", "true"} {
		rows.AddRow(i+1, "group", "openai", nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, value)
	}
	mock.ExpectQuery(`LEFT JOIN settings l ON l.key = 'upstream_group_low_rate_first_'`).WillReturnRows(rows)
	records, err := r.List(context.Background())
	require.NoError(t, err)
	require.Len(t, records, 3)
	require.Nil(t, records[0].LowRateFirst)
	require.False(t, *records[1].LowRateFirst)
	require.True(t, *records[2].LowRateFirst)
	require.NoError(t, mock.ExpectationsWereMet())
}

func TestAdaptiveGroupPolicyTransaction(t *testing.T) {
	for _, op := range []string{"off", "inherit", "rollback"} {
		t.Run(op, func(t *testing.T) {
			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			defer db.Close()
			r := &groupSchedulingProtectionPolicyRepository{db: db}
			off := false
			w := service.GroupSchedulingProtectionPolicyWrite{LowRateFirst: &off}
			mock.ExpectBegin()
			mock.ExpectQuery("SELECT id FROM groups .* FOR UPDATE").WithArgs(int64(7)).WillReturnRows(sqlmock.NewRows([]string{"id"}).AddRow(7))
			mock.ExpectExec("INSERT INTO fork_group_ttft_guard_policies").WillReturnResult(sqlmock.NewResult(1, 1))
			mock.ExpectExec("INSERT INTO fork_group_scheduling_protection_policies").WillReturnResult(sqlmock.NewResult(1, 1))
			if op == "inherit" {
				w.LowRateFirst = nil
				w.ClearLowRateFirst = true
				mock.ExpectExec("DELETE FROM settings WHERE key=").WithArgs("upstream_group_low_rate_first_7").WillReturnResult(sqlmock.NewResult(0, 1))
			} else {
				mock.ExpectExec("INSERT INTO settings .* ON CONFLICT").WithArgs("upstream_group_low_rate_first_7", "false").WillReturnResult(sqlmock.NewResult(1, 1))
			}
			event := mock.ExpectExec("INSERT INTO scheduler_outbox")
			if op == "rollback" {
				event.WillReturnError(errors.New("outbox unavailable"))
				mock.ExpectRollback()
			} else {
				event.WillReturnResult(sqlmock.NewResult(1, 1))
				mock.ExpectCommit()
			}
			_, err = r.Put(context.Background(), 7, w)
			if op == "rollback" {
				require.Error(t, err)
			} else {
				require.NoError(t, err)
			}
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}

func TestAdaptiveConcurrencyChangeInvalidation(t *testing.T) {
	cfg := func(enabled bool, start any) map[string]any {
		return map[string]any{service.AdaptiveConcurrencyExtraKey: map[string]any{"enabled": enabled, "start": start}}
	}
	require.True(t, shouldEnqueueSchedulerOutboxForExtraUpdates(cfg(false, 0)))
	require.True(t, upstreamConcurrencyChanged(nil, cfg(true, 2)))
	require.True(t, upstreamConcurrencyChanged(cfg(true, 2), cfg(true, 3)))
	require.True(t, upstreamConcurrencyChanged(cfg(true, 2), cfg(false, 0)))
	require.False(t, upstreamConcurrencyChanged(cfg(true, 2), cfg(true, 2.0)))
	require.False(t, upstreamConcurrencyChanged(nil, map[string]any{"balance_cny": 10}))
	require.True(t, upstreamConcurrencyChanged(nil, map[string]any{service.UpstreamSchedulerConcurrencyOverrideKey: 20}))
	before, after := cfg(true, 2), cfg(true, 2)
	before[service.UpstreamSchedulerConcurrencyOverrideKey], after[service.UpstreamSchedulerConcurrencyOverrideKey] = 20, 20
	before["upstream_concurrency_snapshot"] = map[string]any{"status": "current", "semantics": "limited", "limit": 8}
	after["upstream_concurrency_snapshot"] = map[string]any{"status": "current", "semantics": "limited", "limit": 5}
	require.True(t, upstreamConcurrencyChanged(before, after))
}

func TestAdaptiveConcurrencyLockedAccountPreservesLatestOptOut(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	defer db.Close()
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	defer client.Close()
	for _, preserve := range []bool{true, false} {
		mock.ExpectQuery(`(?s)SELECT.*FOR NO KEY UPDATE`).
			WillReturnRows(sqlmock.NewRows([]string{"identity", "ollama_group", "ollama_proxy", "enabled", "sync", "snapshot", "ollama_session", "ollama_auto", "ollama_snapshot", "opencode_group", "opencode_auto", "opencode_snapshot", "models", "metadata", "current_extra"}).
				AddRow(true, false, true, nil, nil, nil, nil, nil, nil, false, nil, nil, nil, nil, []byte(`{"adaptive_concurrency":{"enabled":false,"start":0}}`)))
		account := &service.Account{
			ID: 41, Platform: service.PlatformOpenAI, Type: service.AccountTypeOAuth, Concurrency: 10,
			Extra: map[string]any{service.AdaptiveConcurrencyExtraKey: map[string]any{"enabled": true, "start": 4}},
		}
		out, err := lockAndMergeAccountProbeExtra(context.Background(), client, account, service.AccountBillingSettingsUpdate{PreserveAdaptiveConcurrency: preserve})
		require.NoError(t, err)
		enabled, start, valid := service.AdaptiveConcurrencyValues(out)
		require.True(t, valid)
		require.Equal(t, !preserve, enabled)
		if preserve {
			require.Zero(t, start)
		} else {
			require.Equal(t, 4, start)
		}
	}
	require.NoError(t, mock.ExpectationsWereMet())
}
