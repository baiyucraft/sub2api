//go:build distribution_postgres && !integration

package repository

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"os"
	"strconv"
	"testing"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
	_ "github.com/lib/pq"
	"github.com/stretchr/testify/require"
)

// This explicit opt-in suite never skips: it creates a disposable database on
// a loopback PostgreSQL test cluster and does not need Docker or the app server.
// The DSN must address the cluster's postgres database, not application data.
func newNativePostgresTestDatabase(t *testing.T, prefix string) *sql.DB {
	t.Helper()
	if prefix == "" {
		t.Fatal("disposable PostgreSQL database prefix is required")
	}
	for _, r := range prefix {
		if (r < 'a' || r > 'z') && r != '_' {
			t.Fatal("disposable PostgreSQL database prefix must contain lowercase letters or underscores")
		}
	}
	ctx := context.Background()
	raw := os.Getenv("SUB2API_DISTRIBUTION_TEST_POSTGRES_DSN")
	if raw == "" {
		t.Fatal("SUB2API_DISTRIBUTION_TEST_POSTGRES_DSN is required for the explicit PostgreSQL suite")
	}
	u, err := url.Parse(raw)
	if err != nil || u == nil || (u.Scheme != "postgres" && u.Scheme != "postgresql") ||
		(u.Hostname() != "127.0.0.1" && u.Hostname() != "::1") || u.Path != "/postgres" || u.Port() == "" {
		t.Fatal("PostgreSQL test DSN must use a literal loopback host, explicit port and /postgres database")
	}
	port, err := strconv.Atoi(u.Port())
	if err != nil || port < 1024 || port == 5432 {
		t.Fatal("PostgreSQL suite requires a dedicated non-default test port")
	}
	admin, err := sql.Open("postgres", raw)
	if err != nil {
		t.Fatal("could not initialize the isolated PostgreSQL connection")
	}
	t.Cleanup(func() { _ = admin.Close() })
	pingCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	if admin.PingContext(pingCtx) != nil {
		t.Fatal("isolated PostgreSQL test cluster is unavailable")
	}
	name := fmt.Sprintf("%s_%d_%d", prefix, os.Getpid(), time.Now().UnixNano())
	_, err = admin.ExecContext(ctx, `CREATE DATABASE "`+name+`"`)
	require.NoError(t, err)
	t.Cleanup(func() {
		_, dropErr := admin.ExecContext(context.Background(), `DROP DATABASE "`+name+`" WITH (FORCE)`)
		require.NoError(t, dropErr)
	})
	u.Path = "/" + name
	db, err := sql.Open("postgres", u.String())
	require.NoError(t, err)
	t.Cleanup(func() { _ = db.Close() })
	db.SetMaxOpenConns(12)
	return db
}

func TestConfidenceDistributionNativePostgres(t *testing.T) {
	ctx := context.Background()
	db := newNativePostgresTestDatabase(t, "distribution_identity")
	for _, ddl := range []string{
		`CREATE TABLE upstream_keys (id BIGINT PRIMARY KEY, upstream_config_id BIGINT NOT NULL)`,
		`INSERT INTO upstream_keys VALUES (1,1),(2,1),(3,1),(4,1),(5,1),(6,1),(7,1),(8,1)`,
		`CREATE TABLE upstream_confidence_distribution_states (upstream_key_id BIGINT PRIMARY KEY REFERENCES upstream_keys(id) ON DELETE CASCADE, revision BIGINT NOT NULL DEFAULT 1, state_json JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL)`,
		`CREATE TABLE upstream_confidence_fingerprint_states (upstream_key_id BIGINT PRIMARY KEY REFERENCES upstream_keys(id) ON DELETE CASCADE, revision BIGINT NOT NULL DEFAULT 1, state_json JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL)`,
		`CREATE TABLE upstream_events (id BIGSERIAL PRIMARY KEY, upstream_config_id BIGINT NOT NULL, upstream_key_id BIGINT, event_type TEXT NOT NULL, severity TEXT NOT NULL, source TEXT NOT NULL, message TEXT, payload JSONB NOT NULL, occurred_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL)`,
	} {
		_, err := db.ExecContext(ctx, ddl)
		require.NoError(t, err)
	}
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	t.Cleanup(func() { _ = client.Close() })
	repo := &upstreamConfigRepository{client: client}
	t.Run("cross_instance_claim", func(t *testing.T) {
		testConfidenceDistributionConcurrentClaims(t, repo, db, 1)
	})
	t.Run("identity_upgrade_reset_transaction", func(t *testing.T) {
		testConfidenceDistributionIdentityLifecycle(t, repo, db, 2)
	})
	t.Run("stable_sliding_window", func(t *testing.T) {
		testConfidenceDistributionStableWindow(t, repo, db, 3)
	})
	t.Run("v2_exact_client_identity_upgrade", func(t *testing.T) {
		testConfidenceDistributionV2ClientIdentityUpgrade(t, repo, db, 4, true)
	})
	t.Run("v2_changed_client_identity_reset", func(t *testing.T) {
		testConfidenceDistributionV2ClientIdentityUpgrade(t, repo, db, 5, false)
	})
	for i, pendingOutcome := range []string{"idle", "finish", "expire"} {
		t.Run("sampling_policy_"+pendingOutcome, func(t *testing.T) {
			testConfidenceDistributionSamplingPolicyUpgrade(t, repo, db, int64(6+i), pendingOutcome)
		})
	}
	t.Run("scheduled_fingerprint_lease_and_interval", func(t *testing.T) {
		identity := service.NewConfidenceFingerprintIdentity("grok", "grok-4.7", "grok_responses", "https://api.example.test/v1")
		now := time.Now().UTC().Truncate(time.Microsecond)
		const interval = time.Minute
		other := &upstreamConfigRepository{client: client}
		type claimResult struct {
			attempt *service.ConfidenceFingerprintAttempt
			err     error
		}
		start := make(chan struct{})
		results := make(chan claimResult, 2)
		for _, instance := range []*upstreamConfigRepository{repo, other} {
			go func() {
				<-start
				attempt, err := instance.ClaimDueConfidenceFingerprint(ctx, 7, identity, now, interval)
				results <- claimResult{attempt, err}
			}()
		}
		close(start)
		first, second := <-results, <-results
		require.NoError(t, first.err)
		require.NoError(t, second.err)
		require.NotEqual(t, first.attempt == nil, second.attempt == nil)
		owner := first.attempt
		if owner == nil {
			owner = second.attempt
		}
		blocked, err := other.ClaimDueConfidenceFingerprint(ctx, 7, identity, now.Add(interval), interval)
		require.NoError(t, err)
		require.Nil(t, blocked, "the longer lease takes precedence over the configured interval")
		recoveredAt := now.Add(2 * time.Minute)
		recovered, err := other.ClaimDueConfidenceFingerprint(ctx, 7, identity, recoveredAt, interval)
		require.NoError(t, err)
		require.NotNil(t, recovered)
		require.NotEqual(t, owner.Token, recovered.Token)
		evidence := service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible"}
		require.ErrorContains(t, repo.FinishConfidenceFingerprint(ctx, 7, owner, identity, evidence, recoveredAt), "lease lost")
		require.NoError(t, other.FinishConfidenceFingerprint(ctx, 7, recovered, identity, evidence, recoveredAt))
		blocked, err = repo.ClaimDueConfidenceFingerprint(ctx, 7, identity, recoveredAt.Add(time.Second), interval)
		require.NoError(t, err)
		require.Nil(t, blocked, "successful finalization does not allow immediate re-claim")
		schedule, err := repo.LoadConfidenceProbeSchedule(ctx, []int64{7})
		require.NoError(t, err)
		require.True(t, recoveredAt.Equal(schedule[7].LastAttempt))
		require.True(t, schedule[7].LeaseExpires.IsZero())
	})
	t.Run("fingerprint_cross_instance_claim", func(t *testing.T) {
		identity := service.NewConfidenceFingerprintIdentity("openai", "gpt-6.1-sol", "responses", "https://api.example.test/v1")
		start := make(chan struct{})
		results := make(chan *service.ConfidenceFingerprintAttempt, 2)
		errors := make(chan error, 2)
		for range 2 {
			go func() {
				<-start
				attempt, err := repo.ClaimConfidenceFingerprint(ctx, 8, identity, time.Now().UTC())
				results <- attempt
				errors <- err
			}()
		}
		close(start)
		var claimed int
		for range 2 {
			require.NoError(t, <-errors)
			if <-results != nil {
				claimed++
			}
		}
		require.Equal(t, 1, claimed)
	})
}
