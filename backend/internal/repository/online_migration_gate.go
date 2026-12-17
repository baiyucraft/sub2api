package repository

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/x509"
	"database/sql"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/Wei-Shaw/sub2api/migrations"
)

func MigrationVerifyOnly() (bool, error) {
	mode := os.Getenv("SUB2API_MIGRATION_MODE")
	if os.Getenv("SUB2API_ROLLBACK_GATE") != "" && mode == "" {
		mode = "verify-only"
	}
	if os.Getenv("SUB2API_ROLLBACK_GATE") != "" && mode != "verify-only" {
		return false, errors.New("rollback requires verify-only mode")
	}
	switch os.Getenv("SUB2API_RELEASE_MODE") {
	case "blue_green":
		if mode == "" || mode == "verify-only" {
			return true, nil
		}
	case "", "downtime":
		switch mode {
		case "", "auto":
			return false, nil
		case "verify-only":
			return true, nil
		}
	}
	return false, errors.New("invalid or conflicting migration mode")
}

func RequireAutoMigration() error {
	verifyOnly, err := MigrationVerifyOnly()
	if err != nil {
		return err
	}
	if verifyOnly {
		return errors.New("legacy migrations disabled in verify-only mode")
	}
	return nil
}

const preMountedRollbackGate = "/run/sub2api-rollback/active/gate.json"

func verifyMigrationSchema(ctx context.Context, db *sql.DB, fsys fs.FS) error {
	if path := os.Getenv("SUB2API_ROLLBACK_GATE"); path != "" {
		return verifyRollback(ctx, db, fsys, path, path == preMountedRollbackGate)
	}
	plan, err := PlanMigrations(ctx, db, fsys)
	if err != nil {
		return err
	}
	if len(plan.Pending) != 0 {
		return fmt.Errorf("verify-only startup: %d pending migrations", len(plan.Pending))
	}
	return nil
}

func verifyRollback(ctx context.Context, db *sql.DB, fsys fs.FS, path string, preMounted bool) error {
	directory := filepath.Dir(path)
	initial, err := os.Lstat(directory)
	if err != nil || !initial.IsDir() {
		return errors.New("invalid rollback Gate directory")
	}
	gate, err := readOnlineGate(path, "", fsys, true)
	if err != nil {
		return err
	}
	tx, err := db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true, Isolation: sql.LevelReadCommitted})
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err := tx.ExecContext(ctx, fmt.Sprintf("SET LOCAL lock_timeout = %d; SET LOCAL statement_timeout = %d", gate.limits.LockMS, gate.limits.StatementMS)); err != nil {
		return err
	}
	if _, err := tx.ExecContext(ctx, "SELECT pg_advisory_xact_lock_shared($1)", migrationsAdvisoryLockID); err != nil {
		return fmt.Errorf("rollback migration lock: %w", err)
	}
	rows, err := tx.QueryContext(ctx, "SELECT filename, checksum FROM schema_migrations ORDER BY applied_at, filename")
	if err != nil {
		return err
	}
	defer rows.Close()
	extension := make(map[string]int, len(gate.steps))
	for index, step := range gate.steps {
		extension[step.Filename] = index
	}
	var baseline []MigrationRecord
	completed := 0
	for rows.Next() {
		var record MigrationRecord
		if err := rows.Scan(&record.Filename, &record.Checksum); err != nil {
			return err
		}
		index, found := extension[record.Filename]
		if !found {
			if completed != 0 {
				return errors.New("rollback baseline must precede the migration extension")
			}
			baseline = append(baseline, record)
			continue
		}
		if index != completed {
			return errors.New("rollback extension is not an ordered prefix")
		}
		if record.Checksum != gate.steps[index].Checksum {
			return errors.New("rollback extension checksum mismatch")
		}
		completed++
	}
	if err := rows.Err(); err != nil {
		return err
	}
	plan, err := PlanMigrationsFromRecords(fsys, baseline)
	if err != nil {
		return err
	}
	minimum := len(gate.steps)
	if preMounted {
		minimum, err = gate.rollbackProgress(filepath.Join(directory, "progress"))
		if err != nil {
			return err
		}
	}
	current, err := os.Lstat(directory)
	if err != nil || !os.SameFile(initial, current) {
		return errors.New("rollback Gate directory changed during verification")
	}
	if len(plan.Pending) != 0 || !plan.ExistingChecksumsVerified || completed < minimum {
		return errors.New("rollback database differs from the signed migration extension")
	}
	return tx.Commit()
}

func (gate *onlineMigrationGate) rollbackProgress(path string) (int, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return gate.minCompleted, nil
	}
	if err != nil || !info.Mode().IsRegular() || info.Size() < 2 || info.Size() > 21 {
		return 0, errors.New("invalid rollback progress file")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return 0, err
	}
	progress, err := strconv.Atoi(strings.TrimSuffix(string(data), "\n"))
	if err != nil || strconv.Itoa(progress)+"\n" != string(data) || progress < 1 || progress < gate.minCompleted || progress > len(gate.steps) {
		return 0, errors.New("invalid rollback progress value")
	}
	return progress, nil
}

type onlineLimits struct {
	LockMS      int `json:"lock_timeout_ms"`
	StatementMS int `json:"statement_timeout_ms"`
	IndexMS     int `json:"index_timeout_ms"`
	BatchSize   int `json:"batch_size"`
	IntervalMS  int `json:"batch_interval_ms"`
}

type onlineStep struct {
	Filename  string `json:"filename"`
	Checksum  string `json:"checksum"`
	RawSHA256 string `json:"raw_sha256"`
	Kind      string `json:"kind"`
}

type onlineContract struct {
	Schema int          `json:"schema"`
	Limits onlineLimits `json:"limits"`
	Steps  []onlineStep `json:"steps"`
}

type onlineCompletedPrefix []MigrationRecord

func (prefix *onlineCompletedPrefix) UnmarshalJSON(data []byte) error {
	var records []MigrationRecord
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&records); err != nil || len(records) == 0 {
		return errors.New("invalid completed migration prefix")
	}
	*prefix = records
	return nil
}

type onlineCompatibility struct {
	Old             string                `json:"old_image_id"`
	Candidate       string                `json:"candidate_image_id"`
	OldRW           bool                  `json:"old_read_write_verified"`
	CandidateRW     bool                  `json:"candidate_read_write_verified"`
	RollbackRW      bool                  `json:"rollback_read_write_verified"`
	Concurrent      bool                  `json:"concurrent_writes_verified"`
	CompletedPrefix onlineCompletedPrefix `json:"completed_prefix,omitempty"`
}

type onlineBaseline struct {
	Old      string `json:"production_current_image_id"`
	Snapshot string `json:"production_snapshot_sha256"`
	Catalog  string `json:"catalog_sha256"`
	Policy   string `json:"checksum_policy_sha256"`
}

type onlineGateDocument struct {
	Version   int `json:"gate_version"`
	ProfileID int `json:"profile_id"`
	Manifest  struct {
		onlineBaseline
		Schema   int                     `json:"schema"`
		Profile  string                  `json:"profile"`
		Mode     string                  `json:"deployment_mode"`
		Release  string                  `json:"release_id"`
		Commit   string                  `json:"commit_sha"`
		Expires  int64                   `json:"expires_at"`
		Entries  []MigrationCatalogEntry `json:"migration_catalog"`
		Contract json.RawMessage         `json:"online_migration"`
	} `json:"manifest"`
	Evidence struct {
		onlineBaseline
		Candidate     string          `json:"candidate_image_id"`
		Compatibility json.RawMessage `json:"online_migration"`
		Migration     struct {
			Pending  []MigrationRecord `json:"pending"`
			Verified bool              `json:"existing_checksums_verified"`
		} `json:"migration_evidence"`
	} `json:"evidence"`
}

type onlineMigrationGate struct {
	rollback     bool
	release      string
	catalog      string
	expires      time.Time
	limits       onlineLimits
	minCompleted int
	steps        []onlineOperation
}

var (
	onlineImage   = regexp.MustCompile(`^sha256:[a-f0-9]{64}$`)
	onlineDigest  = regexp.MustCompile(`^[a-f0-9]{64}$`)
	onlineCommit  = regexp.MustCompile(`^[a-f0-9]{40}$`)
	onlineRelease = regexp.MustCompile(`^([0-9]+)-([a-f0-9]{12})-[0-9]+-[a-f0-9]{8}$`)
)

func ReadOnlineMigrationGate(path, commit string) (*onlineMigrationGate, error) {
	if os.Getenv("SUB2API_ROLLBACK_GATE") != "" {
		return nil, errors.New("rollback startup cannot execute online migrations")
	}
	return readOnlineGate(path, commit, migrations.FS, false)
}

func readOnlineGate(path, commit string, fsys fs.FS, rollback bool) (*onlineMigrationGate, error) {
	if filepath.Base(path) != "gate.json" {
		return nil, errors.New("online migration requires gate.json")
	}
	document, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	signature, err := os.ReadFile(filepath.Join(filepath.Dir(path), "gate.sig"))
	if err != nil {
		return nil, err
	}
	key, err := os.ReadFile(filepath.Join(filepath.Dir(path), "gate.pub"))
	if err != nil {
		return nil, err
	}
	return verifyOnlineGate(document, signature, key, commit, fsys, rollback)
}

func verifyOnlineGate(document, signature, key []byte, commit string, fsys fs.FS, rollback bool) (*onlineMigrationGate, error) {
	block, rest := pem.Decode(key)
	if block == nil || block.Type != "PUBLIC KEY" || len(bytes.TrimSpace(rest)) != 0 {
		return nil, errors.New("invalid Gate public key")
	}
	parsed, err := x509.ParsePKIXPublicKey(block.Bytes)
	public, ok := parsed.(ed25519.PublicKey)
	if err != nil || !ok || !ed25519.Verify(public, document, signature) {
		return nil, errors.New("online Gate signature verification failed")
	}
	var signed onlineGateDocument
	if err := json.Unmarshal(document, &signed); err != nil {
		return nil, errors.New("invalid online Gate document")
	}
	manifest, evidence := signed.Manifest, signed.Evidence
	if rollback {
		commit = manifest.Commit
	}
	release := onlineRelease.FindStringSubmatch(manifest.Release)
	if signed.Version != 2 || signed.ProfileID < 297 || manifest.Profile != strconv.Itoa(signed.ProfileID) ||
		manifest.Schema != 2 || manifest.Mode != "blue-green" || !onlineCommit.MatchString(commit) || manifest.Commit != commit ||
		release == nil || release[1] != manifest.Profile || release[2] != commit[:12] || manifest.Release != os.Getenv("SUB2API_RELEASE_ID") ||
		manifest.Expires <= 0 || (!rollback && manifest.Expires <= time.Now().Unix()) {
		return nil, errors.New("expired or mismatched online Gate identity")
	}
	var proof onlineCompatibility
	var contract onlineContract
	for _, part := range []struct {
		data   json.RawMessage
		target any
	}{{evidence.Compatibility, &proof}, {manifest.Contract, &contract}} {
		decoder := json.NewDecoder(bytes.NewReader(part.data))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(part.target); err != nil {
			return nil, errors.New("invalid online migration contract or proof")
		}
	}
	if !proof.OldRW || !proof.CandidateRW || !proof.RollbackRW || !proof.Concurrent || !evidence.Migration.Verified ||
		!onlineImage.MatchString(proof.Old) || !onlineImage.MatchString(proof.Candidate) || proof.Candidate == proof.Old ||
		proof.Old != manifest.Old || proof.Candidate != evidence.Candidate || proof.Old != os.Getenv("SUB2API_OLD_IMAGE_ID") ||
		proof.Candidate != os.Getenv("SUB2API_CANDIDATE_IMAGE_ID") || !onlineDigest.MatchString(manifest.Snapshot) ||
		manifest.onlineBaseline != evidence.onlineBaseline || manifest.Policy != MigrationChecksumPolicyDigest() {
		return nil, errors.New("online migration compatibility or baseline mismatch")
	}
	catalog, err := BuildMigrationCatalog(fsys)
	if err != nil {
		return nil, err
	}
	if rollback {
		for _, step := range contract.Steps {
			if !onlineFilename.MatchString(step.Filename) || !onlineDigest.MatchString(step.RawSHA256) || !onlineDigest.MatchString(step.Checksum) ||
				!slices.Contains([]string{"expand", "online_index", "backfill", "compat_trigger"}, step.Kind) || strings.HasSuffix(step.Filename, "_notx.sql") != (step.Kind == "online_index") {
				return nil, errors.New("unknown rollback extension")
			}
			catalog.Entries = append(catalog.Entries, MigrationCatalogEntry{step.Filename, step.Checksum, step.Kind == "online_index"})
		}
		slices.SortFunc(catalog.Entries, func(left, right MigrationCatalogEntry) int { return strings.Compare(left.Filename, right.Filename) })
		catalog.SHA256 = migrationCatalogDigest(catalog.Entries)
	}
	if catalog.SHA256 != manifest.Catalog || !slices.Equal(catalog.Entries, manifest.Entries) {
		return nil, errors.New("online migration catalog mismatch")
	}
	limits := contract.Limits
	if contract.Schema != 1 || contract.Steps == nil || evidence.Migration.Pending == nil ||
		len(contract.Steps) != len(proof.CompletedPrefix)+len(evidence.Migration.Pending) ||
		limits.LockMS < 1 || limits.LockMS > 60000 || limits.StatementMS < 1 || limits.StatementMS > 900000 ||
		limits.IndexMS < 1 || limits.IndexMS > 86400000 || limits.BatchSize < 1 || limits.BatchSize > 100000 || limits.IntervalMS < 1 || limits.IntervalMS > 60000 {
		return nil, errors.New("missing online migration steps or invalid limits")
	}
	gate := &onlineMigrationGate{
		release: manifest.Release, catalog: catalog.SHA256, expires: time.Unix(manifest.Expires, 0), limits: limits,
		rollback: rollback, minCompleted: len(proof.CompletedPrefix),
	}
	signedSteps := slices.Concat(proof.CompletedPrefix, evidence.Migration.Pending)
	for index, step := range contract.Steps {
		if (index > 0 && step.Filename <= contract.Steps[index-1].Filename) || signedSteps[index] != (MigrationRecord{Filename: step.Filename, Checksum: step.Checksum}) {
			return nil, errors.New("online migration signed prefix or pending suffix mismatch")
		}
		if rollback {
			gate.steps = append(gate.steps, onlineOperation{onlineStep: step})
			continue
		}
		operation, err := compileOnlineOperation(fsys, step)
		if err != nil {
			return nil, err
		}
		gate.steps = append(gate.steps, operation)
	}
	return gate, nil
}
