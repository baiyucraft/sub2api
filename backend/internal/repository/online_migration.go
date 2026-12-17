package repository

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"io/fs"
	"regexp"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/migrations"
)

const onlineName = `([a-z_][a-z0-9_]{0,62})`

var (
	onlineFilename = regexp.MustCompile(`^[0-9]+_[a-z0-9_]+\.sql$`)
	onlineExpand   = regexp.MustCompile(`^ALTER TABLE ` + onlineName + ` ADD COLUMN ` + onlineName + ` (?:text|integer|bigint|boolean|timestamp|timestamptz|jsonb|uuid);$`)
	onlineIndex    = regexp.MustCompile(`^CREATE INDEX CONCURRENTLY IF NOT EXISTS ` + onlineName + ` ON ` + onlineName + ` \(` + onlineName + `\);$`)
	onlineBackfill = regexp.MustCompile(`^UPDATE ` + onlineName + ` SET ` + onlineName + ` = ` + onlineName + ` WHERE ` + onlineName + ` IS NULL AND ` + onlineName + ` IS NOT NULL;$`)
	onlineTrigger  = regexp.MustCompile(`^CREATE FUNCTION ` + onlineName + `\(\) RETURNS trigger LANGUAGE plpgsql AS \$\$ BEGIN IF TG_OP = 'UPDATE' AND NEW\.` + onlineName + ` IS DISTINCT FROM OLD\.[a-z0-9_]+ AND NEW\.` + onlineName + ` .* CREATE TRIGGER ` + onlineName + ` BEFORE INSERT OR UPDATE ON ` + onlineName + ` FOR EACH ROW EXECUTE FUNCTION [a-z0-9_]+\(\);$`)
)

const onlineTriggerTemplate = `CREATE FUNCTION %[1]s() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND NEW.%[2]s IS DISTINCT FROM OLD.%[2]s AND NEW.%[3]s IS NOT DISTINCT FROM OLD.%[3]s THEN
    NEW.%[3]s := NEW.%[2]s;
  ELSIF TG_OP = 'INSERT' AND NEW.%[3]s IS NULL THEN
    NEW.%[3]s := NEW.%[2]s;
  ELSE
    NEW.%[2]s := NEW.%[3]s;
  END IF;
  RETURN NEW;
END;
$$;
CREATE TRIGGER %[4]s BEFORE INSERT OR UPDATE ON %[5]s FOR EACH ROW EXECUTE FUNCTION %[1]s();`

const onlineBatchTemplate = `WITH batch AS (
 SELECT tableoid, ctid FROM %[1]s WHERE %[2]s IS NULL AND %[3]s IS NOT NULL
 ORDER BY tableoid, ctid LIMIT $1 FOR UPDATE
)
UPDATE %[1]s AS target SET %[2]s = target.%[3]s FROM batch
WHERE target.tableoid = batch.tableoid AND target.ctid = batch.ctid
  AND target.%[2]s IS NULL AND target.%[3]s IS NOT NULL`

type onlineOperation struct {
	onlineStep
	statement string
	indexName string
	table     string
	column    string
}

func compactSQL(source string) string {
	return strings.Join(strings.Fields(source), " ")
}

func compileOnlineOperation(fsys fs.FS, step onlineStep) (onlineOperation, error) {
	var operation onlineOperation
	if !onlineFilename.MatchString(step.Filename) || strings.HasSuffix(step.Filename, "_notx.sql") != (step.Kind == "online_index") {
		return operation, errors.New("online migration filename or transaction mode mismatch")
	}
	raw, err := fs.ReadFile(fsys, step.Filename)
	if err != nil || step.RawSHA256 != fmt.Sprintf("%x", sha256.Sum256(raw)) || step.Checksum != migrationContentChecksum(string(raw)) {
		return operation, errors.New("online migration byte or checksum mismatch")
	}
	statement := compactSQL(string(raw))
	operation = onlineOperation{onlineStep: step, statement: statement}
	switch step.Kind {
	case "expand":
		if onlineExpand.MatchString(statement) {
			return operation, nil
		}
	case "online_index":
		if match := onlineIndex.FindStringSubmatch(statement); match != nil {
			operation.indexName, operation.table, operation.column = match[1], match[2], match[3]
			return operation, nil
		}
	case "backfill":
		if match := onlineBackfill.FindStringSubmatch(statement); match != nil && match[2] == match[4] && match[3] == match[5] && match[2] != match[3] {
			operation.statement = fmt.Sprintf(onlineBatchTemplate, match[1], match[2], match[3])
			return operation, nil
		}
	case "compat_trigger":
		if match := onlineTrigger.FindStringSubmatch(statement); match != nil && match[2] != match[3] &&
			statement == compactSQL(fmt.Sprintf(onlineTriggerTemplate, match[1], match[2], match[3], match[4], match[5])) {
			return operation, nil
		}
	}
	return onlineOperation{}, fmt.Errorf("unqualified online SQL in %s", step.Filename)
}

type OnlineMigrationResult struct {
	Verified bool              `json:"online_migration_verified"`
	Release  string            `json:"release_id"`
	Catalog  string            `json:"catalog_sha256"`
	Pending  []MigrationRecord `json:"pending"`
}

func (gate *onlineMigrationGate) Apply(ctx context.Context, cfg *config.Config) (OnlineMigrationResult, error) {
	db, err := sql.Open("postgres", cfg.Database.DSNWithTimezone(cfg.Timezone))
	if err != nil {
		return OnlineMigrationResult{}, errors.New("invalid migration database configuration")
	}
	defer db.Close()
	if err := gate.execute(ctx, db, migrations.FS); err != nil {
		return OnlineMigrationResult{}, err
	}
	return OnlineMigrationResult{true, gate.release, gate.catalog, []MigrationRecord{}}, nil
}

func (gate *onlineMigrationGate) execute(ctx context.Context, db *sql.DB, fsys fs.FS) error {
	if gate.rollback {
		return errors.New("rollback Gate is read-only")
	}
	ctx, cancel := context.WithDeadline(ctx, gate.expires)
	defer cancel()
	conn, err := db.Conn(ctx)
	if err != nil {
		return err
	}
	defer func() {
		_ = conn.Raw(func(any) error { return driver.ErrBadConn })
		_ = conn.Close()
	}()
	if _, err := conn.ExecContext(ctx, fmt.Sprintf("SET lock_timeout = %d; SET statement_timeout = %d", gate.limits.LockMS, gate.limits.StatementMS)); err != nil {
		return err
	}
	if _, err := conn.ExecContext(ctx, "SELECT pg_advisory_lock($1)", migrationsAdvisoryLockID); err != nil {
		return fmt.Errorf("online migration lock: %w", err)
	}
	plan, err := readMigrationPlan(ctx, conn, fsys)
	if err != nil {
		return err
	}
	start, err := gate.resumeOffset(plan)
	if err != nil {
		return err
	}
	for index, operation := range gate.steps {
		if index < start {
			if operation.Kind == "online_index" {
				if err := operation.verifyIndex(ctx, conn); err != nil {
					return err
				}
			}
			continue
		}
		if err := operation.apply(ctx, conn, gate.limits); err != nil {
			return fmt.Errorf("online migration paused at %s: %w", operation.Filename, err)
		}
	}
	final, err := readMigrationPlan(ctx, conn, fsys)
	if err != nil {
		return err
	}
	if _, err := gate.resumeOffset(final); err != nil || len(final.Pending) != 0 {
		return errors.New("online migration final verification failed")
	}
	return nil
}

func (gate *onlineMigrationGate) resumeOffset(plan MigrationPlan) (int, error) {
	start := len(gate.steps) - len(plan.Pending)
	if start < gate.minCompleted || plan.CatalogSHA256 != gate.catalog || !plan.ExistingChecksumsVerified || len(plan.Unknown)+len(plan.Conflicts) != 0 {
		return 0, errors.New("online migration plan drift")
	}
	completed := make(map[string]string, start)
	for _, entry := range plan.Existing {
		if entry.Status == "existing" {
			completed[entry.Filename] = entry.Checksum
		}
	}
	for index, operation := range gate.steps {
		if index < start {
			if completed[operation.Filename] != operation.Checksum {
				return 0, errors.New("online migration completed prefix mismatch")
			}
			continue
		}
		pending := plan.Pending[index-start]
		if operation.Filename != pending.Filename || operation.Checksum != pending.Checksum {
			return 0, errors.New("online migration pending suffix mismatch")
		}
	}
	return start, nil
}

func (operation onlineOperation) verifyIndex(ctx context.Context, conn *sql.Conn) error {
	var valid bool
	err := conn.QueryRowContext(ctx, `SELECT i.indisvalid AND i.indisready AND i.indislive AND
 pg_get_indexdef(i.indexrelid) = format('CREATE INDEX %I ON %I.%I USING btree (%I)', $1::text, current_schema(), $2::text, $3::text)
 FROM pg_index i WHERE i.indexrelid = to_regclass(format('%I.%I', current_schema(), $1::text))`, operation.indexName, operation.table, operation.column).Scan(&valid)
	if err != nil || !valid {
		return fmt.Errorf("missing, invalid or mismatched online index %s", operation.indexName)
	}
	return nil
}

func (operation onlineOperation) apply(ctx context.Context, conn *sql.Conn, limits onlineLimits) error {
	if operation.Kind == "online_index" {
		if _, err := conn.ExecContext(ctx, fmt.Sprintf("SET statement_timeout = %d", limits.IndexMS)); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, operation.statement); err != nil {
			return err
		}
		if _, err := conn.ExecContext(ctx, fmt.Sprintf("SET statement_timeout = %d", limits.StatementMS)); err != nil {
			return err
		}
		if err := operation.verifyIndex(ctx, conn); err != nil {
			return err
		}
	}
	for {
		done, err := operation.runTransaction(ctx, conn, limits.BatchSize)
		if err != nil || done {
			return err
		}
		if err := waitForDatabaseInitializationRetry(ctx, time.Duration(limits.IntervalMS)*time.Millisecond); err != nil {
			return err
		}
	}
}

func (operation onlineOperation) runTransaction(ctx context.Context, conn *sql.Conn, batchSize int) (bool, error) {
	tx, err := conn.BeginTx(ctx, nil)
	if err != nil {
		return false, err
	}
	defer tx.Rollback()
	if operation.Kind == "backfill" {
		result, err := tx.ExecContext(ctx, operation.statement, batchSize)
		if err != nil {
			return false, err
		}
		count, err := result.RowsAffected()
		if err != nil {
			return false, err
		}
		if count != 0 {
			return false, tx.Commit()
		}
	} else if operation.Kind != "online_index" {
		if _, err := tx.ExecContext(ctx, operation.statement); err != nil {
			return false, err
		}
	}
	if _, err := tx.ExecContext(ctx, `INSERT INTO schema_migrations (filename, checksum) VALUES ($1, $2)`, operation.Filename, operation.Checksum); err != nil {
		return false, err
	}
	return true, tx.Commit()
}
