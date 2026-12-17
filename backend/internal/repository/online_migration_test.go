package repository

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/x509"
	"database/sql"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"net/url"
	"os"
	osexec "os/exec"
	"path/filepath"
	"strings"
	"testing"
	"testing/fstest"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/lib/pq"
	"github.com/stretchr/testify/require"
)

func onlineFixture(test *testing.T) (fstest.MapFS, onlineContract) {
	test.Helper()
	files := fstest.MapFS{}
	policy := onlineContract{Schema: 1, Limits: onlineLimits{2000, 30000, 900000, 1000, 100}, Steps: []onlineStep{}}
	for _, item := range []struct{ name, kind, sql string }{
		{"001_expand.sql", "expand", "ALTER TABLE online_rows ADD COLUMN next_value text;"},
		{"002_trigger.sql", "compat_trigger", fmt.Sprintf(onlineTriggerTemplate, "sync_values", "next_value", "old_value", "sync_values_trigger", "online_rows")},
		{"003_backfill.sql", "backfill", "UPDATE online_rows SET next_value = old_value WHERE next_value IS NULL AND old_value IS NOT NULL;"},
		{"004_lookup_notx.sql", "online_index", "CREATE INDEX CONCURRENTLY IF NOT EXISTS online_lookup ON online_rows (next_value);"},
	} {
		raw := []byte(item.sql + "\n")
		files[item.name] = &fstest.MapFile{Data: raw}
		policy.Steps = append(policy.Steps, onlineStep{item.name, migrationContentChecksum(item.sql), fmt.Sprintf("%x", sha256.Sum256(raw)), item.kind})
	}
	return files, policy
}

func onlineTestGate(test *testing.T, files fstest.MapFS, policy onlineContract, mutate func(*onlineGateDocument), tamper bool) (*onlineMigrationGate, error) {
	test.Helper()
	catalog, err := BuildMigrationCatalog(files)
	require.NoError(test, err)
	var document onlineGateDocument
	document.Version, document.ProfileID = 2, 297
	manifest, evidence := &document.Manifest, &document.Evidence
	manifest.Schema, manifest.Profile, manifest.Mode = 2, "297", "blue-green"
	commit := strings.Repeat("c", 40)
	manifest.Commit, manifest.Release, manifest.Expires = commit, "297-cccccccccccc-1-abcd1234", time.Now().Unix()+300
	manifest.Entries = catalog.Entries
	manifest.onlineBaseline = onlineBaseline{"sha256:" + strings.Repeat("a", 64), strings.Repeat("d", 64), catalog.SHA256, MigrationChecksumPolicyDigest()}
	evidence.onlineBaseline = manifest.onlineBaseline
	evidence.Candidate = "sha256:" + strings.Repeat("b", 64)
	evidence.Migration.Verified = true
	evidence.Migration.Pending = []MigrationRecord{}
	for _, step := range policy.Steps {
		evidence.Migration.Pending = append(evidence.Migration.Pending, MigrationRecord{step.Filename, step.Checksum})
	}
	manifest.Contract, err = json.Marshal(policy)
	require.NoError(test, err)
	evidence.Compatibility, err = json.Marshal(onlineCompatibility{
		Old: manifest.Old, Candidate: evidence.Candidate, OldRW: true, CandidateRW: true, RollbackRW: true, Concurrent: true,
	})
	require.NoError(test, err)
	test.Setenv("SUB2API_RELEASE_ID", manifest.Release)
	test.Setenv("SUB2API_OLD_IMAGE_ID", manifest.Old)
	test.Setenv("SUB2API_CANDIDATE_IMAGE_ID", evidence.Candidate)
	if mutate != nil {
		mutate(&document)
	}
	public, private, err := ed25519.GenerateKey(nil)
	require.NoError(test, err)
	key, err := x509.MarshalPKIXPublicKey(public)
	require.NoError(test, err)
	data, err := json.Marshal(document)
	require.NoError(test, err)
	signature := ed25519.Sign(private, data)
	if tamper {
		data = append(data, '\n')
	}
	folder := test.TempDir()
	for name, content := range map[string][]byte{"gate.json": data, "gate.sig": signature, "gate.pub": pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: key})} {
		require.NoError(test, os.WriteFile(filepath.Join(folder, name), content, 0600))
	}
	path := filepath.Join(folder, "gate.json")
	test.Setenv("ONLINE_TEST_LAST_GATE", path)
	return readOnlineGate(path, commit, files, false)
}

func signOnlinePrefix(test *testing.T, document *onlineGateDocument, count int) {
	test.Helper()
	evidence := &document.Evidence
	var proof onlineCompatibility
	require.NoError(test, json.Unmarshal(evidence.Compatibility, &proof))
	proof.CompletedPrefix = evidence.Migration.Pending[:count]
	evidence.Migration.Pending = evidence.Migration.Pending[count:]
	encoded, err := json.Marshal(proof)
	require.NoError(test, err)
	evidence.Compatibility = encoded
}

func TestOnlineMigrationSignedSuffix(test *testing.T) {
	files, policy := onlineFixture(test)
	var history []MigrationRecord
	for _, step := range policy.Steps {
		history = append(history, MigrationRecord{step.Filename, step.Checksum})
	}
	for prefix := 0; prefix <= len(history); prefix++ {
		gate, err := onlineTestGate(test, files, policy, func(document *onlineGateDocument) {
			signOnlinePrefix(test, document, prefix)
		}, false)
		require.NoError(test, err)
		for actual := 0; actual <= len(history); actual++ {
			plan, err := PlanMigrationsFromRecords(files, history[:actual])
			require.NoError(test, err)
			offset, err := gate.resumeOffset(plan)
			if actual < prefix {
				require.Error(test, err)
			} else {
				require.NoError(test, err)
				require.Equal(test, actual, offset)
			}
		}
		for _, records := range [][]MigrationRecord{history[1:2], {history[0], history[2]}} {
			plan, err := PlanMigrationsFromRecords(files, records)
			require.NoError(test, err)
			_, err = gate.resumeOffset(plan)
			require.Error(test, err)
		}
	}
	for _, mutate := range []func(*onlineGateDocument){
		func(document *onlineGateDocument) { document.Evidence.Migration.Pending = history[1:] },
		func(document *onlineGateDocument) {
			document.Evidence.Migration.Pending[0].Checksum = history[1].Checksum
			signOnlinePrefix(test, document, 1)
		},
		func(document *onlineGateDocument) {
			signOnlinePrefix(test, document, 1)
			document.Evidence.Migration.Pending = history
		},
		func(document *onlineGateDocument) {
			signOnlinePrefix(test, document, 1)
			document.Evidence.Migration.Pending = history[2:]
		},
	} {
		_, err := onlineTestGate(test, files, policy, mutate, false)
		require.Error(test, err)
	}
}

func TestOnlineMigrationEligibility(test *testing.T) {
	files, policy := onlineFixture(test)
	_, err := onlineTestGate(test, files, policy, nil, false)
	require.NoError(test, err)
	_, err = onlineTestGate(test, files, policy, nil, true)
	require.ErrorContains(test, err, "signature")
	for name, mutate := range map[string]func(*onlineGateDocument){
		"expired":         func(doc *onlineGateDocument) { doc.Manifest.Expires = 1 },
		"old profile":     func(doc *onlineGateDocument) { doc.ProfileID = 296 },
		"wrong release":   func(doc *onlineGateDocument) { doc.Manifest.Release += "a" },
		"wrong mode":      func(doc *onlineGateDocument) { doc.Manifest.Mode = "downtime" },
		"old image drift": func(doc *onlineGateDocument) { doc.Evidence.Old = doc.Evidence.Candidate },
		"candidate drift": func(doc *onlineGateDocument) { doc.Evidence.Candidate = doc.Manifest.Old },
		"snapshot drift":  func(doc *onlineGateDocument) { doc.Manifest.Snapshot = strings.Repeat("f", 64) },
		"missing pending": func(doc *onlineGateDocument) { doc.Evidence.Migration.Pending = nil },
		"null prefix": func(doc *onlineGateDocument) {
			doc.Evidence.Compatibility = []byte(strings.Replace(string(doc.Evidence.Compatibility), `{`, `{"completed_prefix":null,`, 1))
		},
		"empty prefix": func(doc *onlineGateDocument) {
			doc.Evidence.Compatibility = []byte(strings.Replace(string(doc.Evidence.Compatibility), `{`, `{"completed_prefix":[],`, 1))
		},
		"false prefix": func(doc *onlineGateDocument) {
			doc.Evidence.Compatibility = []byte(strings.Replace(string(doc.Evidence.Compatibility), `{`, `{"completed_prefix":false,`, 1))
		},
		"wrong order": func(doc *onlineGateDocument) { doc.Evidence.Migration.Pending[1] = doc.Evidence.Migration.Pending[0] },
		"no rollback": func(doc *onlineGateDocument) {
			doc.Evidence.Compatibility = []byte(strings.Replace(string(doc.Evidence.Compatibility), `"rollback_read_write_verified":true`, `"rollback_read_write_verified":false`, 1))
		},
		"policy drift":  func(doc *onlineGateDocument) { doc.Manifest.Policy = "" },
		"catalog drift": func(doc *onlineGateDocument) { doc.Manifest.Entries = nil },
	} {
		test.Run(name, func(test *testing.T) {
			_, err := onlineTestGate(test, files, policy, mutate, false)
			require.Error(test, err)
		})
	}
	files[policy.Steps[0].Filename].Data = append(files[policy.Steps[0].Filename].Data, '\n')
	_, err = onlineTestGate(test, files, policy, nil, false)
	require.ErrorContains(test, err, "byte or checksum")
	policy.Steps = []onlineStep{}
	_, err = onlineTestGate(test, files, policy, nil, false)
	require.NoError(test, err)
	_, err = onlineTestGate(test, files, policy, nil, true)
	require.ErrorContains(test, err, "signature")
	policy.Limits.BatchSize = 0
	_, err = onlineTestGate(test, files, policy, nil, false)
	require.Error(test, err)
}

func TestOnlineMigrationRejectsUnsafeSQL(test *testing.T) {
	for _, source := range []string{"ALTER TABLE online_rows DROP COLUMN old_value;", "ALTER TABLE online_rows ADD COLUMN next_value text; COMMIT;", "ALTER TABLE online_rows ADD COLUMN next_value text NOT NULL;", "DELETE FROM online_rows;", "DO $$ BEGIN NULL; END $$;"} {
		step := onlineStep{"001_expand.sql", migrationContentChecksum(source), fmt.Sprintf("%x", sha256.Sum256([]byte(source))), "expand"}
		_, err := compileOnlineOperation(fstest.MapFS{step.Filename: {Data: []byte(source)}}, step)
		require.Error(test, err)
	}
}

func TestOnlineMigrationMode(test *testing.T) {
	test.Setenv("SUB2API_ROLLBACK_GATE", "")
	for _, item := range []struct {
		release, mode   string
		verify, invalid bool
	}{
		{"", "", false, false}, {"downtime", "auto", false, false}, {"", "verify-only", true, false}, {"blue_green", "", true, false}, {"blue_green", "auto", false, true}, {"blue_green", "verify-only", true, false}, {"blue-green", "", false, true}, {"", "unknown", false, true},
	} {
		test.Setenv("SUB2API_RELEASE_MODE", item.release)
		test.Setenv("SUB2API_MIGRATION_MODE", item.mode)
		verify, err := MigrationVerifyOnly()
		require.Equal(test, item.invalid, err != nil)
		require.Equal(test, item.verify, verify)
		require.Equal(test, item.invalid || item.verify, RequireAutoMigration() != nil)
	}
}

func TestOnlineMigrationStartupDoesNotSeedSecrets(test *testing.T) {
	client := newSecuritySecretTestClient(test)
	cfg := &config.Config{}
	ctx := context.Background()
	require.Error(test, verifyBootstrapSecret(ctx, client, cfg))
	cfg.JWT.Secret = strings.Repeat("a", 32)
	require.NoError(test, verifyBootstrapSecret(ctx, client, cfg))
	require.Zero(test, client.SecuritySecret.Query().CountX(ctx))
	existing := strings.Repeat("b", 32)
	client.SecuritySecret.Create().SetKey(securitySecretKeyJWT).SetValue(existing).SaveX(ctx)
	require.NoError(test, verifyBootstrapSecret(ctx, client, cfg))
	require.Equal(test, existing, cfg.JWT.Secret)
	require.Equal(test, existing, client.SecuritySecret.Query().OnlyX(ctx).Value)
}

func openOnlineTestDatabase(test *testing.T, schema string) *sql.DB {
	test.Helper()
	require.Regexp(test, `^online_test_[0-9]+$`, schema)
	dsn := os.Getenv("SUB2API_ONLINE_TEST_DSN")
	if dsn == "" {
		test.Skip("requires an isolated SUB2API_ONLINE_TEST_DSN")
	}
	endpoint, err := url.Parse(dsn)
	require.NoError(test, err)
	require.True(test, strings.HasPrefix(endpoint.Path, "/sub2api_online_test"))
	query := endpoint.Query()
	query.Set("search_path", schema)
	endpoint.RawQuery = query.Encode()
	db, err := sql.Open("postgres", endpoint.String())
	require.NoError(test, err)
	test.Cleanup(func() { _ = db.Close() })
	var name string
	require.NoError(test, db.QueryRow("SELECT current_database()").Scan(&name))
	require.Equal(test, "/"+name, endpoint.Path)
	return db
}

func onlineTestDatabase(test *testing.T) *sql.DB {
	test.Helper()
	schema := fmt.Sprintf("online_test_%d", time.Now().UnixNano())
	db := openOnlineTestDatabase(test, schema)
	_, err := db.Exec("CREATE SCHEMA " + schema)
	require.NoError(test, err)
	test.Cleanup(func() { _, err := db.Exec("DROP SCHEMA " + schema + " CASCADE"); require.NoError(test, err) })
	return db
}

func oldOnlineCatalog() fstest.MapFS {
	return fstest.MapFS{"000_base.sql": {Data: []byte("CREATE TABLE online_rows(id int PRIMARY KEY, old_value text);")}}
}

func verifyOldOnlineProcess(test *testing.T, schema string) {
	test.Helper()
	db := openOnlineTestDatabase(test, schema)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	verifyOnly, err := MigrationVerifyOnly()
	require.NoError(test, err)
	require.True(test, verifyOnly)
	if os.Getenv("SUB2API_ONLINE_RESTART_TEST_MOUNT") == "active" {
		require.NoError(test, verifyRollback(ctx, db, oldOnlineCatalog(), os.Getenv("SUB2API_ROLLBACK_GATE"), true))
	} else {
		require.NoError(test, verifyMigrationSchema(ctx, db, oldOnlineCatalog()))
	}
	var value string
	require.NoError(test, db.QueryRowContext(ctx, "SELECT old_value FROM online_rows WHERE id=1").Scan(&value))
	require.Equal(test, "candidate", value)
	_, err = db.ExecContext(ctx, `UPDATE online_rows SET old_value='restart' WHERE id=1`)
	require.NoError(test, err)
}

func restartOldOnlineProcess(test *testing.T, ctx context.Context, db *sql.DB, path, mount string) {
	test.Helper()
	var schema string
	require.NoError(test, db.QueryRowContext(ctx, "SELECT current_schema()").Scan(&schema))
	binary, err := os.Executable()
	require.NoError(test, err)
	restart := osexec.CommandContext(ctx, binary, "-test.run=^TestOnlineMigrationPostgres$")
	restart.Env = append(os.Environ(), "SUB2API_ONLINE_RESTART_TEST_SCHEMA="+schema,
		"SUB2API_ROLLBACK_GATE="+path, "SUB2API_ONLINE_RESTART_TEST_MOUNT="+mount)
	output, err := restart.CombinedOutput()
	require.NoError(test, err, "%s", output)
	var value string
	require.NoError(test, db.QueryRowContext(ctx, "SELECT old_value FROM online_rows WHERE id=1").Scan(&value))
	require.Equal(test, "restart", value)
}

func onlinePostgresResignAndRestart(test *testing.T) {
	test.Setenv("SUB2API_ROLLBACK_GATE", "")
	test.Setenv("SUB2API_MIGRATION_MODE", "")
	test.Setenv("SUB2API_RELEASE_MODE", "")
	db := onlineTestDatabase(test)
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	old := oldOnlineCatalog()
	require.NoError(test, applyMigrationsFS(ctx, db, old))
	test.Setenv("SUB2API_RELEASE_MODE", "blue_green")
	files, policy := onlineFixture(test)
	files["000_base.sql"] = old["000_base.sql"]
	for _, step := range policy.Steps[2:] {
		delete(files, step.Filename)
	}
	policy.Steps = policy.Steps[:2]
	exec := func(statement string, args ...any) {
		test.Helper()
		_, err := db.ExecContext(ctx, statement, args...)
		require.NoError(test, err)
	}
	fresh := func(document *onlineGateDocument) { signOnlinePrefix(test, document, 1) }
	expired := func(document *onlineGateDocument) {
		fresh(document)
		document.Manifest.Expires = time.Now().Unix() - 1
	}
	missing, err := onlineTestGate(test, files, policy, fresh, false)
	require.NoError(test, err)
	require.ErrorContains(test, missing.execute(ctx, db, files), "plan drift")
	require.ErrorContains(test, verifyRollback(ctx, db, old, os.Getenv("ONLINE_TEST_LAST_GATE"), true), "differs")
	require.NoError(test, verifyMigrationSchema(ctx, db, old))
	_, err = onlineTestGate(test, files, policy, func(document *onlineGateDocument) {
		document.Manifest.Expires = time.Now().Unix() - 1
	}, false)
	require.ErrorContains(test, err, "expired")
	empty := os.Getenv("ONLINE_TEST_LAST_GATE")
	exec(`INSERT INTO online_rows(id,old_value) VALUES (1,'candidate')`)
	restartOldOnlineProcess(test, ctx, db, empty, "active")
	require.ErrorContains(test, verifyRollback(ctx, db, old, empty, false), "differs")
	emptyProgress := filepath.Join(filepath.Dir(empty), "progress")
	require.NoError(test, os.WriteFile(emptyProgress, []byte("0\n"), 0600))
	require.ErrorContains(test, verifyRollback(ctx, db, old, empty, true), "invalid rollback progress")
	require.NoError(test, os.Remove(emptyProgress))
	exec(`UPDATE schema_migrations SET filename='unknown.sql' WHERE filename='000_base.sql'`)
	require.ErrorContains(test, verifyRollback(ctx, db, old, empty, true), "missing from candidate")
	exec(`UPDATE schema_migrations SET filename='000_base.sql' WHERE filename='unknown.sql'`)
	exec(`UPDATE schema_migrations SET checksum='bad' WHERE filename='000_base.sql'`)
	require.ErrorContains(test, verifyRollback(ctx, db, old, empty, true), "checksum conflict")
	exec(`UPDATE schema_migrations SET checksum=$1 WHERE filename='000_base.sql'`, migrationContentChecksum(string(old["000_base.sql"].Data)))
	original, err := onlineTestGate(test, files, policy, nil, false)
	require.NoError(test, err)
	exec(`ALTER TABLE schema_migrations ADD CONSTRAINT stop_b CHECK (filename <> '002_trigger.sql')`)
	require.ErrorContains(test, original.execute(ctx, db, files), "paused at 002_trigger.sql")
	exec(`ALTER TABLE schema_migrations DROP CONSTRAINT stop_b`)
	plan, err := PlanMigrations(ctx, db, files)
	require.NoError(test, err)
	require.Len(test, plan.Pending, 1)
	require.Equal(test, policy.Steps[1].Filename, plan.Pending[0].Filename)
	require.Equal(test, policy.Steps[0].Checksum, plan.Existing[1].Checksum)
	partial := os.Getenv("ONLINE_TEST_LAST_GATE")
	exec(`UPDATE online_rows SET old_value='candidate' WHERE id=1`)
	restartOldOnlineProcess(test, ctx, db, partial, "active")
	exec(`UPDATE schema_migrations SET filename='002_trigger.sql', checksum=$1 WHERE filename='001_expand.sql'`, policy.Steps[1].Checksum)
	require.ErrorContains(test, verifyRollback(ctx, db, old, partial, true), "ordered prefix")
	exec(`UPDATE schema_migrations SET filename='001_expand.sql', checksum=$1 WHERE filename='002_trigger.sql'`, policy.Steps[0].Checksum)
	exec(`DELETE FROM schema_migrations WHERE filename='000_base.sql'`)
	require.ErrorContains(test, verifyRollback(ctx, db, old, partial, true), "differs")
	exec(`INSERT INTO schema_migrations(filename,checksum,applied_at) VALUES ('000_base.sql',$1,now()+interval '1 day')`, migrationContentChecksum(string(old["000_base.sql"].Data)))
	require.ErrorContains(test, verifyRollback(ctx, db, old, partial, true), "baseline must precede")
	exec(`UPDATE schema_migrations SET applied_at=(SELECT applied_at-interval '1 second' FROM schema_migrations WHERE filename='001_expand.sql') WHERE filename='000_base.sql'`)
	_, err = onlineTestGate(test, files, policy, expired, false)
	require.ErrorContains(test, err, "expired")
	resignedPath := os.Getenv("ONLINE_TEST_LAST_GATE")
	test.Setenv("SUB2API_ROLLBACK_GATE", resignedPath)
	require.ErrorContains(test, verifyMigrationSchema(ctx, db, old), "differs")
	exec(`UPDATE online_rows SET old_value='candidate' WHERE id=1`)
	restartOldOnlineProcess(test, ctx, db, resignedPath, "active")
	progress := filepath.Join(filepath.Dir(resignedPath), "progress")
	for _, invalid := range []string{"", "0\n", "3\n", "01\n", "1", "1\r\n", "+1\n", "1\n1\n", "-1\n"} {
		require.NoError(test, os.WriteFile(progress, []byte(invalid), 0600))
		require.ErrorContains(test, verifyRollback(ctx, db, old, resignedPath, true), "invalid rollback progress")
	}
	require.NoError(test, os.WriteFile(progress, []byte("1\n"), 0600))
	require.NoError(test, verifyRollback(ctx, db, old, resignedPath, true))
	blocker, err := db.BeginTx(ctx, nil)
	require.NoError(test, err)
	defer blocker.Rollback()
	_, err = blocker.ExecContext(ctx, "SELECT pg_advisory_xact_lock($1)", migrationsAdvisoryLockID)
	require.NoError(test, err)
	result := make(chan error, 1)
	go func() { result <- verifyRollback(ctx, db, old, resignedPath, true) }()
	require.Eventually(test, func() bool {
		var waiting bool
		return db.QueryRowContext(ctx, `SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND NOT granted
			AND mode='ShareLock' AND classid=$1 AND objid=$2)`, migrationsAdvisoryLockID>>32, migrationsAdvisoryLockID&0xffffffff).Scan(&waiting) == nil && waiting
	}, 1500*time.Millisecond, 10*time.Millisecond)
	require.NoError(test, os.WriteFile(progress+".new", []byte("2\n"), 0600))
	require.NoError(test, os.Rename(progress+".new", progress))
	require.NoError(test, blocker.Rollback())
	require.ErrorContains(test, <-result, "differs")
	test.Setenv("SUB2API_ROLLBACK_GATE", "")
	resigned, err := onlineTestGate(test, files, policy, fresh, false)
	require.NoError(test, err)
	exec(`UPDATE schema_migrations SET checksum=$1 WHERE filename='001_expand.sql'`, policy.Steps[1].Checksum)
	require.ErrorContains(test, resigned.execute(ctx, db, files), "checksum conflict")
	exec(`UPDATE schema_migrations SET checksum=$1 WHERE filename='001_expand.sql'`, policy.Steps[0].Checksum)
	require.NoError(test, resigned.execute(ctx, db, files))
	require.NoError(test, resigned.execute(ctx, db, files))
	require.NoError(test, verifyMigrationSchema(ctx, db, files))
	exec(`UPDATE schema_migrations SET applied_at=applied_at+interval '1 day' WHERE filename='001_expand.sql'`)
	require.ErrorContains(test, verifyRollback(ctx, db, old, resignedPath, true), "ordered prefix")
	exec(`UPDATE schema_migrations SET applied_at=applied_at-interval '1 day' WHERE filename='001_expand.sql'`)
	exec(`UPDATE online_rows SET next_value='candidate' WHERE id=1`)
	restartOldOnlineProcess(test, ctx, db, resignedPath, "active")
	exec(`UPDATE online_rows SET next_value='candidate' WHERE id=1`)
	_, err = onlineTestGate(test, files, policy, expired, true)
	require.ErrorContains(test, err, "signature")
	_, err = readOnlineGate(os.Getenv("ONLINE_TEST_LAST_GATE"), "", old, true)
	require.ErrorContains(test, err, "signature")
	_, err = onlineTestGate(test, files, policy, expired, false)
	require.ErrorContains(test, err, "expired")
	path := os.Getenv("ONLINE_TEST_LAST_GATE")
	test.Setenv("SUB2API_ROLLBACK_GATE", path)
	require.Error(test, RequireAutoMigration())
	_, err = ReadOnlineMigrationGate(path, strings.Repeat("c", 40))
	require.ErrorContains(test, err, "rollback startup")
	rollback, err := readOnlineGate(path, "", old, true)
	require.NoError(test, err)
	require.ErrorContains(test, rollback.execute(ctx, db, old), "read-only")
	restartOldOnlineProcess(test, ctx, db, path, "direct")
	var value string
	require.NoError(test, db.QueryRowContext(ctx, "SELECT next_value FROM online_rows WHERE id=1").Scan(&value))
	require.Equal(test, "restart", value)
	for _, variable := range []string{"SUB2API_OLD_IMAGE_ID", "SUB2API_CANDIDATE_IMAGE_ID", "SUB2API_RELEASE_ID"} {
		test.Run(variable, func(test *testing.T) {
			test.Setenv(variable, "sha256:"+strings.Repeat("f", 64))
			require.Error(test, verifyMigrationSchema(ctx, db, old))
		})
	}
	exec(`UPDATE schema_migrations SET checksum=$1 WHERE filename='001_expand.sql'`, policy.Steps[1].Checksum)
	require.ErrorContains(test, verifyMigrationSchema(ctx, db, old), "checksum mismatch")
}

func TestOnlineMigrationPostgres(test *testing.T) {
	if schema := os.Getenv("SUB2API_ONLINE_RESTART_TEST_SCHEMA"); schema != "" {
		verifyOldOnlineProcess(test, schema)
		return
	}
	test.Run("resign_and_restart", onlinePostgresResignAndRestart)
	test.Setenv("SUB2API_ROLLBACK_GATE", "")
	db := onlineTestDatabase(test)
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	exec := func(statement string, args ...any) {
		test.Helper()
		_, err := db.ExecContext(ctx, statement, args...)
		require.NoError(test, err)
	}
	count := func(statement string) int {
		test.Helper()
		var result int
		require.NoError(test, db.QueryRowContext(ctx, statement).Scan(&result))
		return result
	}
	files, policy := onlineFixture(test)
	policy.Limits = onlineLimits{120, 3000, 12000, 10, 50}
	gate, err := onlineTestGate(test, files, policy, nil, false)
	require.NoError(test, err)
	test.Setenv("SUB2API_RELEASE_MODE", "blue_green")
	require.Error(test, verifyMigrationSchema(ctx, db, files))
	require.Error(test, applyMigrationsFS(ctx, db, files))
	require.Equal(test, 0, count("SELECT count(*) FROM pg_tables WHERE schemaname=current_schema()"))
	exec(schemaMigrationsTableDDL)
	exec(`CREATE TABLE online_rows(id int PRIMARY KEY, old_value text); INSERT INTO online_rows SELECT id, 'legacy' FROM generate_series(1,100) id`)
	require.Error(test, verifyMigrationSchema(ctx, db, files))
	for _, lock := range []string{fmt.Sprintf("SELECT pg_advisory_xact_lock(%d)", migrationsAdvisoryLockID), "LOCK TABLE online_rows IN ROW EXCLUSIVE MODE"} {
		blocker, err := db.BeginTx(ctx, nil)
		require.NoError(test, err)
		_, err = blocker.ExecContext(ctx, lock)
		require.NoError(test, err)
		started := time.Now()
		err = gate.execute(ctx, db, files)
		require.NoError(test, blocker.Rollback())
		var pgErr *pq.Error
		require.True(test, errors.As(err, &pgErr), "expected lock timeout, got %v", err)
		require.Equal(test, "55P03", string(pgErr.Code))
		require.GreaterOrEqual(test, time.Since(started), 100*time.Millisecond)
		require.Equal(test, 0, count("SELECT count(*) FROM schema_migrations"))
	}
	exec(`CREATE FUNCTION delay_record() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_sleep(2); RETURN NEW; END; $$;
		CREATE TRIGGER delay_record BEFORE INSERT ON schema_migrations FOR EACH ROW EXECUTE FUNCTION delay_record()`)
	shortPolicy := policy
	shortPolicy.Limits.StatementMS = 300
	limited, err := onlineTestGate(test, files, shortPolicy, nil, false)
	require.NoError(test, err)
	var timeout *pq.Error
	err = limited.execute(ctx, db, files)
	require.True(test, errors.As(err, &timeout), "expected statement timeout, got %v", err)
	require.Equal(test, "57014", string(timeout.Code))
	require.Equal(test, 0, count("SELECT count(*) FROM schema_migrations"))
	exec(`DROP TRIGGER delay_record ON schema_migrations`)
	exec(`ALTER TABLE schema_migrations ADD CONSTRAINT fail_record CHECK (filename <> '001_expand.sql')`)
	require.Error(test, gate.execute(ctx, db, files))
	require.Equal(test, 0, count(`SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() AND table_name='online_rows' AND column_name='next_value'`))
	exec(`ALTER TABLE schema_migrations DROP CONSTRAINT fail_record`)
	partial, interrupt := context.WithCancel(ctx)
	defer interrupt()
	done := make(chan error, 1)
	go func() { done <- gate.execute(partial, db, files) }()
	require.Eventually(test, func() bool {
		var rows int
		return db.QueryRowContext(ctx, "SELECT count(*) FROM online_rows WHERE next_value IS NOT NULL").Scan(&rows) == nil && rows >= 10 && rows < 100
	}, 5*time.Second, 10*time.Millisecond)
	exec(`INSERT INTO online_rows (id, old_value) VALUES (101,'old-writer'); UPDATE online_rows SET next_value = 'new-writer' WHERE id = 99`)
	interrupt()
	require.ErrorIs(test, <-done, context.Canceled)
	require.Equal(test, 2, count("SELECT count(*) FROM schema_migrations"))
	require.Equal(test, 2, count("SELECT count(*) FROM online_rows WHERE next_value = old_value AND old_value IN ('old-writer','new-writer')"))
	_, err = db.ExecContext(ctx, "CREATE UNIQUE INDEX CONCURRENTLY online_lookup ON online_rows (old_value)")
	require.Error(test, err)
	require.Equal(test, 1, count("SELECT count(*) FROM pg_index WHERE indexrelid='online_lookup'::regclass AND NOT indisvalid"))
	require.ErrorContains(test, gate.execute(ctx, db, files), "invalid or mismatched")
	require.Equal(test, 3, count("SELECT count(*) FROM schema_migrations"))
	exec("DROP INDEX CONCURRENTLY online_lookup")
	exec("CREATE INDEX CONCURRENTLY online_lookup ON online_rows (old_value)")
	require.ErrorContains(test, gate.execute(ctx, db, files), "invalid or mismatched")
	exec("DROP INDEX CONCURRENTLY online_lookup")
	exec(`ALTER TABLE schema_migrations ADD CONSTRAINT fail_record CHECK (filename <> '004_lookup_notx.sql')`)
	require.Error(test, gate.execute(ctx, db, files))
	require.Equal(test, 1, count("SELECT count(*) FROM pg_index WHERE indexrelid='online_lookup'::regclass AND indisvalid"))
	exec(`ALTER TABLE schema_migrations DROP CONSTRAINT fail_record`)
	require.NoError(test, gate.execute(ctx, db, files))
	require.NoError(test, gate.execute(ctx, db, files))
	require.NoError(test, verifyMigrationSchema(ctx, db, files))
	require.Equal(test, 4, count("SELECT count(*) FROM schema_migrations"))
	exec(`INSERT INTO online_rows(id,next_value) VALUES (102,'candidate'); UPDATE online_rows SET old_value='rolled-back' WHERE id=101`)
	require.Equal(test, 102, count("SELECT count(*) FROM online_rows WHERE old_value = next_value"))
	require.Equal(test, 1, count("SELECT count(*) FROM online_rows WHERE old_value='candidate'"))
	require.Equal(test, 1, count("SELECT count(*) FROM online_rows WHERE next_value='rolled-back'"))
	test.Run("rollback", func(test *testing.T) {
		old := fstest.MapFS{}
		require.Error(test, verifyMigrationSchema(ctx, db, old))
		test.Setenv("SUB2API_ROLLBACK_GATE", os.Getenv("ONLINE_TEST_LAST_GATE"))
		require.NoError(test, verifyMigrationSchema(ctx, db, old))
		require.Error(test, verifyMigrationSchema(ctx, db, files))
		exec("UPDATE schema_migrations SET checksum='bad' WHERE filename='001_expand.sql'")
		require.Error(test, verifyMigrationSchema(ctx, db, old))
		exec("UPDATE schema_migrations SET checksum=$1 WHERE filename='001_expand.sql'", policy.Steps[0].Checksum)
		test.Setenv("SUB2API_CANDIDATE_IMAGE_ID", "wrong")
		require.Error(test, verifyMigrationSchema(ctx, db, old))
	})
	policy.Steps = []onlineStep{}
	noChanges, err := onlineTestGate(test, files, policy, nil, false)
	require.NoError(test, err)
	require.NoError(test, noChanges.execute(ctx, db, files))
	exec(`DELETE FROM schema_migrations WHERE filename='002_trigger.sql'`)
	require.Error(test, noChanges.execute(ctx, db, files))
	require.Error(test, gate.execute(ctx, db, files))
	exec(`INSERT INTO schema_migrations(filename,checksum) VALUES ('unknown.sql','bad')`)
	require.Error(test, verifyMigrationSchema(ctx, db, files))
}
