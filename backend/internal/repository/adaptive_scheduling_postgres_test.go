//go:build adaptivepg

package repository

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"strconv"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/Wei-Shaw/sub2api/migrations"
	_ "github.com/lib/pq"
	"github.com/stretchr/testify/require"
)

// The integration target is a disposable loopback PostgreSQL instance. Use
// session-local tables so a missing migration cannot affect existing data.
func TestAdaptivePostgresGroupPolicy(t *testing.T) {
	port, err := strconv.ParseUint(os.Getenv("SUB2API_TEST_PG_PORT"), 10, 16)
	require.NoError(t, err)
	require.Positive(t, port)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	db, err := sql.Open("postgres", fmt.Sprintf("host=127.0.0.1 port=%d user=postgres dbname=postgres sslmode=disable connect_timeout=3", port))
	require.NoError(t, err)
	defer db.Close()
	db.SetMaxOpenConns(1)
	_, err = db.ExecContext(ctx, `
 SET search_path=pg_temp;
 CREATE TEMP TABLE groups(id bigint PRIMARY KEY, name text, platform text, deleted_at timestamptz, sort_order int);
 INSERT INTO groups VALUES(7,'one','openai',NULL,1),(8,'two','openai',NULL,2);
 CREATE TEMP TABLE settings(key text PRIMARY KEY,value text NOT NULL,updated_at timestamptz);
 CREATE TEMP TABLE fork_group_ttft_guard_policies(group_id bigint PRIMARY KEY,mode text,degradation_ttft_seconds int,min_samples int,created_at timestamptz,updated_at timestamptz);
 CREATE TEMP TABLE fork_group_scheduling_protection_policies(group_id bigint PRIMARY KEY,cache_mode text,threshold_percent float8,recovery_threshold_percent float8,min_valid_requests int,priority text,created_at timestamptz,updated_at timestamptz);
 CREATE TEMP TABLE scheduler_outbox(event_type text,account_id bigint,group_id bigint,payload jsonb,dedup_key text UNIQUE);`)
	require.NoError(t, err)
	migration, err := migrations.FS.ReadFile("327_adaptive_scheduling.sql")
	require.NoError(t, err)
	_, err = db.ExecContext(ctx, string(migration))
	require.NoError(t, err)
	_, err = db.ExecContext(ctx, "UPDATE settings SET value='false' WHERE key=$1", service.SettingKeyAdaptiveScheduling)
	require.NoError(t, err)
	_, err = db.ExecContext(ctx, string(migration))
	require.NoError(t, err)
	var preserved string
	require.NoError(t, db.QueryRowContext(ctx, "SELECT value FROM settings WHERE key=$1", service.SettingKeyAdaptiveScheduling).Scan(&preserved))
	require.Equal(t, "false", preserved)
	repo := &groupSchedulingProtectionPolicyRepository{db: db}
	on := true
	write := service.GroupSchedulingProtectionPolicyWrite{LowRateFirst: &on, Priority: "cache_first"}
	_, err = repo.Put(ctx, 7, write)
	require.NoError(t, err)
	write.LowRateFirst = nil
	_, err = repo.Put(ctx, 7, write)
	require.NoError(t, err)
	rows, err := repo.List(ctx)
	require.NoError(t, err)
	require.Len(t, rows, 2)
	require.True(t, *rows[0].LowRateFirst)
	require.Nil(t, rows[1].LowRateFirst)
	_, err = db.ExecContext(ctx, "DROP TABLE scheduler_outbox")
	require.NoError(t, err)
	write.ClearLowRateFirst = true
	_, err = repo.Put(ctx, 7, write)
	require.Error(t, err)
	saved, err := repo.Get(ctx, 7)
	require.NoError(t, err)
	require.True(t, *saved.LowRateFirst)
}
