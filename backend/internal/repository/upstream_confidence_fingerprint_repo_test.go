package repository

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"database/sql/driver"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"maps"
	"testing"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/DATA-DOG/go-sqlmock"
	dbent "github.com/Wei-Shaw/sub2api/ent"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/stretchr/testify/require"
	_ "modernc.org/sqlite"
)

func confidenceFingerprintTestInt64Ptr(value int64) *int64 { return &value }

func newConfidenceFingerprintSQLite(t *testing.T) (*upstreamConfigRepository, *sql.DB) {
	t.Helper()
	db, err := sql.Open("sqlite", fmt.Sprintf("file:fingerprint-%s?mode=memory&cache=shared&_pragma=foreign_keys(1)", t.Name()))
	require.NoError(t, err)
	db.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = db.Close() })
	for _, ddl := range []string{
		`CREATE TABLE upstream_keys (id INTEGER PRIMARY KEY)`,
		`INSERT INTO upstream_keys (id) VALUES (1),(2)`,
		`CREATE TABLE upstream_confidence_fingerprint_states (upstream_key_id BIGINT PRIMARY KEY REFERENCES upstream_keys(id) ON DELETE CASCADE, revision BIGINT NOT NULL DEFAULT 1, state_json JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL)`,
	} {
		_, err := db.Exec(ddl)
		require.NoError(t, err)
	}
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.SQLite, db)))
	t.Cleanup(func() { _ = client.Close() })
	return &upstreamConfigRepository{client: client}, db
}

func TestConfidenceProbeScheduleSurvivesCompletionAndIdentityChange(t *testing.T) {
	repo, _ := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	now := time.Date(2026, 11, 30, 2, 0, 0, 0, time.UTC)
	identity := service.NewConfidenceFingerprintIdentity("grok", "grok-4.7", "grok_responses", "https://api.example.test/v1")
	changed := service.NewConfidenceFingerprintIdentity("grok", "grok-4.7", "grok_responses", "https://other.example.test/v1")
	const interval = 5 * time.Minute

	attempt, err := repo.ClaimDueConfidenceFingerprint(ctx, 1, identity, now, interval)
	require.NoError(t, err)
	require.NotNil(t, attempt)
	require.NoError(t, repo.FinishConfidenceFingerprint(ctx, 1, attempt, identity, service.ConfidenceFingerprintEvidence{
		ProtocolStatus: "unknown", Observation: &service.ConfidenceProbeObservation{Result: "timeout", Phase: "after_first_token"},
	}, now.Add(time.Minute)))

	restarted := &upstreamConfigRepository{client: repo.client}
	schedule, err := restarted.LoadConfidenceProbeSchedule(ctx, []int64{1, 2})
	require.NoError(t, err)
	require.True(t, now.Equal(schedule[1].LastAttempt))
	require.True(t, schedule[1].LeaseExpires.IsZero())
	require.True(t, schedule[2].LastAttempt.IsZero())
	blocked, err := restarted.ClaimDueConfidenceFingerprint(ctx, 1, changed, now.Add(interval-time.Second), interval)
	require.NoError(t, err)
	require.Nil(t, blocked, "identity changes must respect the per-Key interval")

	next, err := restarted.ClaimDueConfidenceFingerprint(ctx, 1, changed, now.Add(interval), interval)
	require.NoError(t, err)
	require.NotNil(t, next)
	require.NotEqual(t, attempt.SeriesID, next.SeriesID)
	schedule, err = restarted.LoadConfidenceProbeSchedule(ctx, []int64{1})
	require.NoError(t, err)
	require.True(t, now.Add(interval).Equal(schedule[1].LastAttempt))
	require.True(t, now.Add(interval+2*time.Minute).Equal(schedule[1].LeaseExpires))
	read, err := restarted.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: changed})
	require.NoError(t, err)
	require.Empty(t, read[1].State.Samples, "the old timeout remains in the old identity")
}

func TestConfidenceFingerprintRepositoryRestartLeaseAndIdentity(t *testing.T) {
	repo, _ := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	now := time.Date(2026, 10, 28, 1, 0, 0, 0, time.UTC)
	identity := service.NewConfidenceFingerprintIdentity("deepseek", "deepseek-chat", "openai_chat_completions", "https://api.example.test/v1")
	identity.Components["credential"] = "credential-digest"
	attempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now)
	require.NoError(t, err)
	require.NotNil(t, attempt)
	require.Equal(t, "protocol", attempt.Method)
	blocked, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now.Add(time.Second))
	require.NoError(t, err)
	require.Nil(t, blocked)
	require.NoError(t, repo.FinishConfidenceFingerprint(ctx, 1, attempt, identity, service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", Shape: "chat"}, now.Add(2*time.Second)))
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: identity})
	require.NoError(t, err)
	require.Empty(t, reads[1].State.Samples, "protocol-only evidence does not consume attribution sample capacity")
	require.NotNil(t, reads[1].State.LastProtocolEvidence)
	require.Equal(t, "compatible", reads[1].State.LastProtocolEvidence.Evidence.ProtocolStatus)

	changed := service.NewConfidenceFingerprintIdentity("deepseek", "deepseek-reasoner", "openai_chat_completions", "https://api.example.test/v1")
	changed.Components["credential"] = "credential-digest"
	reads, err = repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: changed})
	require.NoError(t, err)
	require.Nil(t, reads[1].State, "a changed mapped model must not reuse the previous series")
	next, err := repo.ClaimConfidenceFingerprint(ctx, 1, changed, now.Add(3*time.Second))
	require.NoError(t, err)
	require.NotNil(t, next)
	require.NotEqual(t, attempt.SeriesID, next.SeriesID)
	require.Equal(t, int64(2), next.Sequence, "rotation sequence survives identity changes")

	stale := *next
	stale.Token = "stale-token"
	require.Error(t, repo.FinishConfidenceFingerprint(ctx, 1, &stale, changed, service.ConfidenceFingerprintEvidence{}, now.Add(4*time.Second)))
}

func TestConfidenceFingerprintRepositoryBatchIsolationAndCascade(t *testing.T) {
	repo, db := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	now := time.Now().UTC()
	first := service.NewConfidenceFingerprintIdentity("anthropic", "claude-sonnet", "anthropic_messages", "https://api.example.test")
	second := service.NewConfidenceFingerprintIdentity("gemini", "gemini-flash", "gemini_stream_generate_content", "https://generativelanguage.googleapis.com")
	for id, identity := range map[int64]service.ConfidenceFingerprintIdentity{1: first, 2: second} {
		attempt, err := repo.ClaimConfidenceFingerprint(ctx, id, identity, now)
		require.NoError(t, err)
		require.NoError(t, repo.FinishConfidenceFingerprint(ctx, id, attempt, identity, service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible"}, now.Add(time.Second)))
	}
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: first, 2: second})
	require.NoError(t, err)
	require.Empty(t, reads[1].State.Samples)
	require.Empty(t, reads[2].State.Samples)
	require.NotNil(t, reads[1].State.LastProtocolEvidence)
	require.NotNil(t, reads[2].State.LastProtocolEvidence)
	_, err = db.Exec(`DELETE FROM upstream_keys WHERE id=1`)
	require.NoError(t, err)
	var count int
	require.NoError(t, db.QueryRow(`SELECT count(*) FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=1`).Scan(&count))
	require.Zero(t, count)
}

func TestConfidenceFingerprintRepositoryBatchDecodeFailureIsolation(t *testing.T) {
	identity := service.NewConfidenceFingerprintIdentity("openai", "gpt-6.1-sol", "responses", "https://api.example.test")
	healthy, err := service.NewConfidenceFingerprintState(identity)
	require.NoError(t, err)
	healthyRaw, err := json.Marshal(healthy)
	require.NoError(t, err)
	invalid := *healthy
	invalid.NextSequence = 0
	invalidRaw, err := json.Marshal(invalid)
	require.NoError(t, err)

	for _, tc := range []struct {
		name string
		raw  string
	}{
		{"malformed_json", `{"policy_version":1,`},
		{"invalid_state", string(invalidRaw)},
	} {
		t.Run(tc.name+"/sqlite", func(t *testing.T) {
			repo, db := newConfidenceFingerprintSQLite(t)
			now := time.Date(2026, 10, 28, 5, 0, 0, 0, time.UTC)
			for id, raw := range map[int64]string{1: tc.raw, 2: string(healthyRaw)} {
				_, err := db.Exec(`INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id,revision,state_json,updated_at) VALUES (?,7,?,?)`, id, raw, now)
				require.NoError(t, err)
			}
			reads, err := repo.LoadConfidenceFingerprints(context.Background(), map[int64]service.ConfidenceFingerprintIdentity{1: identity, 2: identity})
			require.NoError(t, err)
			require.Error(t, reads[1].Err)
			require.Nil(t, reads[1].State)
			require.NoError(t, reads[2].Err)
			require.Equal(t, healthy, reads[2].State)
			for id, want := range map[int64]string{1: tc.raw, 2: string(healthyRaw)} {
				var raw string
				var revision int64
				require.NoError(t, db.QueryRow(`SELECT state_json,revision FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=?`, id).Scan(&raw, &revision))
				require.Equal(t, want, raw, "batch reads must not repair stored state")
				require.Equal(t, int64(7), revision)
			}
		})
		t.Run(tc.name+"/postgres_reader", func(t *testing.T) {
			db, mock, err := sqlmock.New()
			require.NoError(t, err)
			client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
			t.Cleanup(func() { _ = client.Close() })
			repo := &upstreamConfigRepository{client: client}
			mock.ExpectQuery(`SELECT upstream_key_id,state_json FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=ANY\(\$1\)`).
				WithArgs(sqlmock.AnyArg()).
				WillReturnRows(sqlmock.NewRows([]string{"upstream_key_id", "state_json"}).AddRow(1, tc.raw).AddRow(2, string(healthyRaw)))
			reads, err := repo.LoadConfidenceFingerprints(context.Background(), map[int64]service.ConfidenceFingerprintIdentity{1: identity, 2: identity})
			require.NoError(t, err)
			require.Error(t, reads[1].Err)
			require.Nil(t, reads[1].State)
			require.NoError(t, reads[2].Err)
			require.Equal(t, healthy, reads[2].State)
			require.NoError(t, mock.ExpectationsWereMet())
		})
	}
}

func TestConfidenceFingerprintAdaptiveRouteKeepsReadableSeries(t *testing.T) {
	repo, _ := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	now := time.Date(2026, 10, 28, 3, 0, 0, 0, time.UTC)
	account := &service.Account{
		ID: 12, UpstreamKeyID: confidenceFingerprintTestInt64Ptr(1), Type: service.AccountTypeAPIKey, Platform: service.PlatformDeepseek,
		Credentials: map[string]any{
			"api_key": "deepseek-key", "api_protocol": service.APIProtocolAdaptive,
			"api_base_urls": map[string]any{
				service.APIProtocolChatCompletions: "https://chat.example/v1",
				service.APIProtocolResponses:       "https://responses.example/v1",
				service.APIProtocolAnthropic:       "https://anthropic.example",
			},
		},
	}
	identity, ok := service.ConfidenceFingerprintIdentityForAccount(account, "deepseek-chat")
	require.True(t, ok)
	attempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now)
	require.NoError(t, err)
	require.NotNil(t, attempt)
	require.NoError(t, repo.FinishConfidenceFingerprint(ctx, 1, attempt, identity, service.ConfidenceFingerprintEvidence{
		ProtocolStatus: "compatible", Shape: "openai_chat_completions",
	}, now.Add(time.Second)))
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: identity})
	require.NoError(t, err)
	require.NotNil(t, reads[1].State)
	require.Empty(t, reads[1].State.Samples)
	require.Equal(t, "openai_chat_completions", reads[1].State.LastProtocolEvidence.Evidence.Shape)

	next, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now.Add(2*time.Second))
	require.NoError(t, err)
	require.NotNil(t, next)
	require.Equal(t, int64(2), next.Sequence)
}

func TestConfidenceFingerprintRepositoryLegacyJSONKeepsSamplesSequenceAndPending(t *testing.T) {
	repo, db := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	identity := service.NewConfidenceFingerprintIdentity("openai", "gpt-6.1-sol", "responses", "https://api.example.test")
	identity.Components["credential"] = "credential-digest"
	now := time.Date(2026, 10, 28, 5, 0, 0, 0, time.UTC)
	legacy := `{"policy_version":1,"series_id":"legacy-series","fingerprint":"` + identity.Fingerprint + `","components":{"platform":"openai","baseline":"","challenge":"health-structure-v1","normalization":"response-shape-v1","protocol":"responses","endpoint":"endpoint-digest","credential":"credential-digest"},"next_sequence":9,"pending":{"series_id":"legacy-series","token":"legacy-token","method":"behavioral","observed_at":"2026-10-28T04:58:00Z","sequence":8},"lease_expires":"2026-10-28T05:01:00Z","samples":[{"observed_at":"2026-10-28T04:00:00Z","method":"behavioral","evidence":{"protocol_status":"compatible"}}]}`
	_, err := db.Exec(`INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id, revision, state_json, updated_at) VALUES (1, 1, ?, ?)`, legacy, now)
	require.NoError(t, err)

	blocked, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now)
	require.NoError(t, err)
	require.Nil(t, blocked)
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: identity})
	require.NoError(t, err)
	require.Equal(t, int64(9), reads[1].State.NextSequence)
	require.Len(t, reads[1].State.Samples, 1)
	require.Equal(t, "behavioral", reads[1].State.Pending.Method)
	require.Zero(t, reads[1].State.SamplingPolicyVersion, "read-only loading must not rewrite legacy state")
	require.Empty(t, reads[1].State.Components["model"], "blocked claims and reads must not upgrade legacy components")
	require.Equal(t, "legacy-token", reads[1].State.Pending.Token)
	legacySamples := reads[1].State.Samples

	next, err := repo.ClaimConfidenceFingerprint(ctx, 1, identity, now.Add(2*time.Minute))
	require.NoError(t, err)
	require.NotNil(t, next)
	require.Equal(t, int64(9), next.Sequence)
	require.Equal(t, "distribution", next.Method)
	reads, err = repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: identity})
	require.NoError(t, err)
	require.Len(t, reads[1].State.Samples, 1)
	require.Equal(t, legacySamples, reads[1].State.Samples)
	require.Equal(t, "legacy-series", reads[1].State.SeriesID)
	require.Equal(t, identity.Fingerprint, reads[1].State.Fingerprint)
	require.Equal(t, identity.Model, reads[1].State.Components["model"])
	require.Equal(t, service.ConfidenceFingerprintSamplingPolicyVersion, reads[1].State.SamplingPolicyVersion)
}

func TestConfidenceFingerprintNumericBaselineUpgradeLoadIsReadOnly(t *testing.T) {
	repo, db := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	oldIdentity, newIdentity := confidenceFingerprintNumericBaselineIdentities()
	state := confidenceFingerprintNumericBaselineState(t, oldIdentity, "protocol")
	raw, err := json.Marshal(state)
	require.NoError(t, err)
	_, err = db.Exec(`INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id,revision,state_json,updated_at) VALUES (1,5,?,?)`, string(raw), time.Now().UTC())
	require.NoError(t, err)

	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: newIdentity})
	require.NoError(t, err)
	got := reads[1].State
	require.NotNil(t, got)
	require.Equal(t, newIdentity.Fingerprint, got.Fingerprint)
	require.Equal(t, state.SeriesID, got.SeriesID)
	require.Equal(t, state.NextSequence, got.NextSequence)
	require.Equal(t, int64(4), got.MethodSequences["chanshui_behavioral"])
	require.Zero(t, got.MethodSequences["modeltrace_numeric"])
	require.Equal(t, []string{"chanshui_behavioral", "behavioral"}, confidenceFingerprintMethods(got.Samples))
	require.NotNil(t, got.LastProtocolEvidence)
	require.Equal(t, "compatible", got.LastProtocolEvidence.Evidence.ProtocolStatus)
	require.Equal(t, "last-protocol", got.LastProtocolEvidence.Evidence.Shape)
	require.Empty(t, got.LastProtocolEvidence.Evidence.Numbers)
	require.Equal(t, newIdentity.Components["baseline_modeltrace_numeric"], got.Components["baseline_modeltrace_numeric"])
	require.Equal(t, oldIdentity.Fingerprint, got.Components[confidenceFingerprintNumericBaselineUpgradeFrom])

	var stored string
	var revision int64
	require.NoError(t, db.QueryRow(`SELECT state_json,revision FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=1`).Scan(&stored, &revision))
	require.Equal(t, string(raw), stored, "Load must not persist an upgrade")
	require.Equal(t, int64(5), revision)
}

func TestConfidenceFingerprintNumericBaselineUpgradeClaimInvalidatesOnlyNumericLease(t *testing.T) {
	for _, tc := range []struct {
		name        string
		pendingMode string
	}{
		{name: "numeric_pending", pendingMode: "modeltrace_numeric"},
		{name: "behavioral_pending", pendingMode: "chanshui_behavioral"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			repo, db := newConfidenceFingerprintSQLite(t)
			ctx := context.Background()
			oldIdentity, newIdentity := confidenceFingerprintNumericBaselineIdentities()
			now := time.Date(2026, 11, 26, 6, 0, 0, 0, time.UTC)
			state := confidenceFingerprintNumericBaselineState(t, oldIdentity, tc.pendingMode)
			raw, err := json.Marshal(state)
			require.NoError(t, err)
			_, err = db.Exec(`INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id,revision,state_json,updated_at) VALUES (1,5,?,?)`, string(raw), now)
			require.NoError(t, err)

			if tc.pendingMode == "modeltrace_numeric" {
				err := repo.FinishConfidenceFingerprint(ctx, 1, state.Pending, newIdentity, service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible"}, now)
				require.ErrorContains(t, err, "numeric baseline changed during probe")
				var revision int64
				require.NoError(t, db.QueryRow(`SELECT revision FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=1`).Scan(&revision))
				require.Equal(t, int64(5), revision, "rejecting the old numeric result must leave the state untouched")
			}

			attempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, newIdentity, now)
			require.NoError(t, err)
			if tc.pendingMode == "chanshui_behavioral" {
				require.Nil(t, attempt, "an active nonnumeric lease blocks a second claim")
			} else {
				require.NotNil(t, attempt)
				require.Equal(t, int64(12), attempt.Sequence)
				require.Equal(t, "modeltrace_numeric", attempt.Method)
				require.Equal(t, int64(1), attempt.MethodSequence)
			}

			reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: newIdentity})
			require.NoError(t, err)
			got := reads[1].State
			require.NotNil(t, got)
			require.Equal(t, state.SeriesID, got.SeriesID)
			wantNextSequence := int64(12)
			if tc.pendingMode == "modeltrace_numeric" {
				wantNextSequence++
			}
			require.Equal(t, wantNextSequence, got.NextSequence)
			require.Equal(t, int64(4), got.MethodSequences["chanshui_behavioral"])
			require.Equal(t, []string{"chanshui_behavioral", "behavioral"}, confidenceFingerprintMethods(got.Samples))
			require.NotNil(t, got.LastProtocolEvidence)
			require.Equal(t, newIdentity.Fingerprint, got.Fingerprint)
			if tc.pendingMode == "chanshui_behavioral" {
				require.Equal(t, state.Pending.Token, got.Pending.Token)
				require.Equal(t, "chanshui_behavioral", got.Pending.Method)
				// The request was claimed before the bank upgrade and can finish
				// with its original identity without downgrading the persisted state.
				require.NoError(t, repo.FinishConfidenceFingerprint(ctx, 1, state.Pending, oldIdentity, service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", Shape: "chat"}, now.Add(time.Second)))
				reads, err = repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: newIdentity})
				require.NoError(t, err)
				require.Equal(t, newIdentity.Fingerprint, reads[1].State.Fingerprint)
				require.Nil(t, reads[1].State.Pending)
			} else {
				require.NotEqual(t, state.Pending.Token, got.Pending.Token)
				require.Error(t, repo.FinishConfidenceFingerprint(ctx, 1, state.Pending, oldIdentity, service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible"}, now.Add(time.Second)))
				reads, err = repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: newIdentity})
				require.NoError(t, err)
				require.Equal(t, newIdentity.Fingerprint, reads[1].State.Fingerprint, "stale numeric finish must not rebuild the series")
				require.Equal(t, state.SeriesID, reads[1].State.SeriesID)
			}
		})
	}
}

func TestConfidenceFingerprintNumericBaselineUpgradeRejectsUnrelatedIdentityChanges(t *testing.T) {
	repo, db := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	oldIdentity, newIdentity := confidenceFingerprintNumericBaselineIdentities()
	state := confidenceFingerprintNumericBaselineState(t, oldIdentity, "")
	raw, err := json.Marshal(state)
	require.NoError(t, err)
	_, err = db.Exec(`INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id,revision,state_json,updated_at) VALUES (1,1,?,?)`, string(raw), time.Now().UTC())
	require.NoError(t, err)

	unrelated := newIdentity
	unrelated.Components = make(map[string]string, len(newIdentity.Components))
	for key, value := range newIdentity.Components {
		unrelated.Components[key] = value
	}
	unrelated.Components["credential"] = "changed-credential"
	unrelated.Fingerprint = confidenceFingerprintIdentityDigest(unrelated.Components)
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: unrelated})
	require.NoError(t, err)
	require.Nil(t, reads[1].State, "an unrelated identity change must start a separate series")
	claimed, err := repo.ClaimConfidenceFingerprint(ctx, 1, unrelated, time.Now().UTC())
	require.NoError(t, err)
	require.NotNil(t, claimed)
	require.NotEqual(t, state.SeriesID, claimed.SeriesID)
}

func TestConfidenceFingerprintFirstNumericBaselinePreservesProtocolEvidence(t *testing.T) {
	repo, _ := newConfidenceFingerprintSQLite(t)
	ctx := context.Background()
	now := time.Date(2026, 11, 26, 6, 0, 0, 0, time.UTC)
	const responses = "openai_responses"
	identityFor := func(model, protocol, endpoint, credential string) service.ConfidenceFingerprintIdentity {
		t.Helper()
		keyID := int64(1)
		account := &service.Account{
			ID: 11, Type: service.AccountTypeAPIKey, Platform: service.PlatformOpenAI, UpstreamKeyID: &keyID,
			Credentials: map[string]any{"api_key": credential, "base_url": endpoint},
		}
		identity, ok := service.ConfidenceFingerprintIdentityForProtocol(account, model, protocol)
		require.True(t, ok)
		return identity
	}
	newIdentity := identityFor("gpt-6.2-sol", responses, "https://upstream.example", "fixture-key")
	require.NotEmpty(t, newIdentity.Components[confidenceFingerprintNumericBaselineKey])
	require.NotContains(t, newIdentity.Components, "baseline_chanshui_behavioral")
	// Reconstruct the persisted identity generated for this model before the new bank.
	oldIdentity := newIdentity
	oldIdentity.Components = maps.Clone(newIdentity.Components)
	delete(oldIdentity.Components, confidenceFingerprintNumericBaselineKey)
	oldIdentity.Baseline, oldIdentity.Challenge, oldIdentity.Normalize = "", "health-structure-v1", "response-shape-v1"
	oldIdentity.Components["baseline"] = oldIdentity.Baseline
	oldIdentity.Components["challenge"] = oldIdentity.Challenge
	oldIdentity.Components["normalization"] = oldIdentity.Normalize
	oldIdentity.Fingerprint = confidenceFingerprintIdentityDigestForComponents(oldIdentity.Components)

	oldAttempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, oldIdentity, now)
	require.NoError(t, err)
	require.NotNil(t, oldAttempt)
	require.Contains(t, []string{"protocol", "distribution"}, oldAttempt.Method)
	evidence := service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", Route: responses, Shape: "response", FinishClass: "stop"}
	require.NoError(t, repo.FinishConfidenceFingerprint(ctx, 1, oldAttempt, oldIdentity, evidence, now.Add(time.Second)))
	for _, tc := range []struct {
		component, model, protocol, endpoint, credential string
	}{
		{"endpoint", "gpt-6.2-sol", responses, "https://other.example", "fixture-key"},
		{"credential", "gpt-6.2-sol", responses, "https://upstream.example", "other-key"},
		{"model", "gpt-6.2-astra", responses, "https://upstream.example", "fixture-key"},
		{"protocol", "gpt-6.2-sol", "openai_chat_completions", "https://upstream.example", "fixture-key"},
	} {
		t.Run(tc.component, func(t *testing.T) {
			changed := identityFor(tc.model, tc.protocol, tc.endpoint, tc.credential)
			require.NotEmpty(t, changed.Components[confidenceFingerprintNumericBaselineKey])
			require.NotEqual(t, newIdentity.Components[tc.component], changed.Components[tc.component])
			reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: changed})
			require.NoError(t, err)
			require.Nil(t, reads[1].State)
		})
	}
	reads, err := repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: newIdentity})
	require.NoError(t, err)
	projected := reads[1].State
	require.NotNil(t, projected)
	require.Equal(t, oldAttempt.SeriesID, projected.SeriesID)
	require.Equal(t, oldAttempt.Sequence+1, projected.NextSequence)
	require.Equal(t, newIdentity.Fingerprint, projected.Fingerprint)
	require.Empty(t, projected.Samples)
	require.Empty(t, projected.MethodSequences)
	require.NotNil(t, projected.LastProtocolEvidence)
	require.Equal(t, evidence, projected.LastProtocolEvidence.Evidence)

	nextAttempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, newIdentity, now.Add(2*time.Second))
	require.NoError(t, err)
	require.NotNil(t, nextAttempt)
	require.Equal(t, oldAttempt.SeriesID, nextAttempt.SeriesID)
	require.Equal(t, oldAttempt.Sequence+1, nextAttempt.Sequence)
	reads, err = repo.LoadConfidenceFingerprints(ctx, map[int64]service.ConfidenceFingerprintIdentity{1: oldIdentity})
	require.NoError(t, err)
	require.Nil(t, reads[1].State, "the write path must persist the upgraded identity")
}

func TestConfidenceFingerprintNumericBaselineUpgradeClaimRetriesAfterCASRace(t *testing.T) {
	db, mock, err := sqlmock.New()
	require.NoError(t, err)
	client := dbent.NewClient(dbent.Driver(entsql.OpenDB(dialect.Postgres, db)))
	t.Cleanup(func() { _ = client.Close() })
	repo := &upstreamConfigRepository{client: client}
	ctx := context.Background()
	oldIdentity, newIdentity := confidenceFingerprintNumericBaselineIdentities()
	now := time.Date(2026, 11, 26, 6, 0, 0, 0, time.UTC)
	oldState := confidenceFingerprintNumericBaselineState(t, oldIdentity, "")
	oldRaw, err := json.Marshal(oldState)
	require.NoError(t, err)
	winnerState := confidenceFingerprintNumericBaselineState(t, oldIdentity, "")
	require.True(t, upgradeConfidenceFingerprintNumericBaseline(winnerState, newIdentity))
	winnerState.LastProtocolEvidence.Evidence.Shape = "concurrent-writer"
	winnerRaw, err := json.Marshal(winnerState)
	require.NoError(t, err)

	selectState := func(raw string, revision int64) {
		mock.ExpectBegin()
		mock.ExpectQuery(`SELECT state_json, revision FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=\$1`).
			WithArgs(int64(1)).
			WillReturnRows(sqlmock.NewRows([]string{"state_json", "revision"}).AddRow(raw, revision))
	}
	selectState(string(oldRaw), 5)
	mock.ExpectExec(`UPDATE upstream_confidence_fingerprint_states SET state_json=\$1,revision=revision\+1,updated_at=\$2 WHERE upstream_key_id=\$3 AND revision=\$4`).
		WithArgs(sqlmock.AnyArg(), now.UTC(), int64(1), int64(5)).
		WillReturnResult(sqlmock.NewResult(0, 0))
	mock.ExpectRollback()
	selectState(string(winnerRaw), 6)
	mock.ExpectExec(`UPDATE upstream_confidence_fingerprint_states SET state_json=\$1,revision=revision\+1,updated_at=\$2 WHERE upstream_key_id=\$3 AND revision=\$4`).
		WithArgs(confidenceFingerprintProtocolShape("concurrent-writer"), now.UTC(), int64(1), int64(6)).
		WillReturnResult(sqlmock.NewResult(0, 1))
	mock.ExpectCommit()

	attempt, err := repo.ClaimConfidenceFingerprint(ctx, 1, newIdentity, now)
	require.NoError(t, err)
	require.NotNil(t, attempt)
	require.Equal(t, oldState.SeriesID, attempt.SeriesID)
	require.Equal(t, int64(12), attempt.Sequence)
	require.NoError(t, mock.ExpectationsWereMet())
}

type confidenceFingerprintProtocolShape string

func (shape confidenceFingerprintProtocolShape) Match(value driver.Value) bool {
	raw, ok := value.(string)
	if !ok {
		return false
	}
	var state service.ConfidenceFingerprintState
	return json.Unmarshal([]byte(raw), &state) == nil && state.LastProtocolEvidence != nil &&
		state.LastProtocolEvidence.Evidence.Shape == string(shape)
}

func confidenceFingerprintNumericBaselineIdentities() (service.ConfidenceFingerprintIdentity, service.ConfidenceFingerprintIdentity) {
	components := map[string]string{
		"platform": "openai", "model": "gpt-example", "protocol": "responses", "endpoint": "endpoint-digest",
		"credential": "credential-digest", "challenge": "reference-probe-suite-v1", "normalization": "reference-feature-v1",
		"baseline_chanshui_behavioral": "chanshui-v3e-test", "baseline_modeltrace_numeric": "modeltrace-numeric-old",
		"baseline": "chanshui-v3e-test+modeltrace-numeric-old",
	}
	old := service.ConfidenceFingerprintIdentity{Version: service.ConfidenceFingerprintIdentityVersion, Platform: "openai", Model: "gpt-example", Protocol: "responses", Components: components}
	old.Fingerprint = confidenceFingerprintIdentityDigestForComponents(components)
	newComponents := make(map[string]string, len(components))
	for key, value := range components {
		newComponents[key] = value
	}
	newComponents["baseline_modeltrace_numeric"] = "modeltrace-numeric-new"
	newComponents["baseline"] = "chanshui-v3e-test+modeltrace-numeric-new"
	newIdentity := old
	newIdentity.Components = newComponents
	newIdentity.Fingerprint = confidenceFingerprintIdentityDigestForComponents(newComponents)
	return old, newIdentity
}

func confidenceFingerprintIdentityDigest(components map[string]string) string {
	return confidenceFingerprintIdentityDigestForComponents(components)
}

func confidenceFingerprintIdentityDigestForComponents(components map[string]string) string {
	raw, _ := json.Marshal(components)
	digest := sha256.Sum256(raw)
	return hex.EncodeToString(digest[:])
}

func confidenceFingerprintNumericBaselineState(t *testing.T, identity service.ConfidenceFingerprintIdentity, pendingMethod string) *service.ConfidenceFingerprintState {
	t.Helper()
	state, err := service.NewConfidenceFingerprintState(identity)
	require.NoError(t, err)
	state.SeriesID = "numeric-upgrade-series"
	state.NextSequence = 12
	state.MethodSequences = map[string]int64{"chanshui_behavioral": 4, "modeltrace_numeric": 6}
	state.Samples = []service.ConfidenceFingerprintSample{
		{ObservedAt: time.Date(2026, 11, 26, 4, 0, 0, 0, time.UTC), Method: "chanshui_behavioral", MethodSequence: 4, Evidence: service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", MethodSequence: 4, Feature: []float64{1, 2, 3, 4, 5, 6}}},
		{ObservedAt: time.Date(2026, 11, 26, 4, 1, 0, 0, time.UTC), Method: "modeltrace_numeric", MethodSequence: 4, Evidence: service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", MethodSequence: 4, Numbers: []int{1, 2, 3}}},
		{ObservedAt: time.Date(2026, 11, 26, 4, 2, 0, 0, time.UTC), Method: "behavioral", Evidence: service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", Shape: "legacy"}},
	}
	state.LastProtocolEvidence = &service.ConfidenceFingerprintSample{
		ObservedAt: time.Date(2026, 11, 26, 4, 3, 0, 0, time.UTC), Method: "protocol",
		Evidence: service.ConfidenceFingerprintEvidence{ProtocolStatus: "compatible", Shape: "last-protocol", Numbers: []int{1, 2, 3}},
	}
	if pendingMethod != "" {
		state.Pending = &service.ConfidenceFingerprintAttempt{
			SeriesID: state.SeriesID, Token: "old-lease-token", Method: pendingMethod,
			ObservedAt: time.Date(2026, 11, 26, 5, 59, 0, 0, time.UTC), Sequence: 11,
			MethodSequence: state.MethodSequences[pendingMethod],
		}
		state.LeaseExpires = time.Date(2026, 11, 26, 6, 2, 0, 0, time.UTC)
	}
	return state
}

func confidenceFingerprintMethods(samples []service.ConfidenceFingerprintSample) []string {
	methods := make([]string, 0, len(samples))
	for _, sample := range samples {
		methods = append(methods, sample.Method)
	}
	return methods
}
