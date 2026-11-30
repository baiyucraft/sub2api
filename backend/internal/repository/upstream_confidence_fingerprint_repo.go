package repository

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"strings"
	"time"

	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/lib/pq"
)

var _ service.ConfidenceFingerprintRepository = (*upstreamConfigRepository)(nil)

const (
	confidenceFingerprintNumericBaselineKey         = "baseline_modeltrace_numeric"
	confidenceFingerprintBaselineKey                = "baseline"
	confidenceFingerprintNumericBaselineUpgradeFrom = "baseline_modeltrace_numeric_upgrade_from"
	confidenceFingerprintNumericMethod              = "modeltrace_numeric"
)

func (r *upstreamConfigRepository) fingerprintDB() (*sql.DB, error) {
	if r == nil || r.client == nil {
		return nil, errors.New("confidence fingerprint database unavailable")
	}
	driver, ok := r.client.Driver().(*entsql.Driver)
	if !ok {
		return nil, errors.New("confidence fingerprint SQL driver unavailable")
	}
	return driver.DB(), nil
}

func readConfidenceFingerprintState(ctx context.Context, tx *sql.Tx, keyID int64) (*service.ConfidenceFingerprintState, int64, error) {
	var raw []byte
	var revision int64
	err := tx.QueryRowContext(ctx, `SELECT state_json, revision FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=$1`, keyID).Scan(&raw, &revision)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, 0, nil
	}
	if err != nil {
		return nil, 0, err
	}
	state := new(service.ConfidenceFingerprintState)
	if err := json.Unmarshal(raw, state); err != nil {
		return nil, 0, fmt.Errorf("decode confidence fingerprint state: %w", err)
	}
	if err := state.Validate(); err != nil {
		return nil, 0, err
	}
	return state, revision, nil
}

func saveConfidenceFingerprintState(ctx context.Context, tx *sql.Tx, keyID, revision int64, state *service.ConfidenceFingerprintState, now time.Time) (bool, error) {
	raw, err := json.Marshal(state)
	if err != nil {
		return false, err
	}
	if revision == 0 {
		result, err := tx.ExecContext(ctx, `INSERT INTO upstream_confidence_fingerprint_states (upstream_key_id,revision,state_json,updated_at) VALUES ($1,1,$2,$3) ON CONFLICT (upstream_key_id) DO NOTHING`, keyID, string(raw), now.UTC())
		return confidenceDistributionChanged(result, err)
	}
	result, err := tx.ExecContext(ctx, `UPDATE upstream_confidence_fingerprint_states SET state_json=$1,revision=revision+1,updated_at=$2 WHERE upstream_key_id=$3 AND revision=$4`, string(raw), now.UTC(), keyID, revision)
	return confidenceDistributionChanged(result, err)
}

func (r *upstreamConfigRepository) ClaimConfidenceFingerprint(ctx context.Context, keyID int64, identity service.ConfidenceFingerprintIdentity, now time.Time) (*service.ConfidenceFingerprintAttempt, error) {
	return r.claimConfidenceFingerprint(ctx, keyID, identity, now, 0)
}

func (r *upstreamConfigRepository) ClaimDueConfidenceFingerprint(ctx context.Context, keyID int64, identity service.ConfidenceFingerprintIdentity, now time.Time, interval time.Duration) (*service.ConfidenceFingerprintAttempt, error) {
	if interval <= 0 {
		return nil, errors.New("confidence probe interval must be positive")
	}
	return r.claimConfidenceFingerprint(ctx, keyID, identity, now, interval)
}

func (r *upstreamConfigRepository) claimConfidenceFingerprint(ctx context.Context, keyID int64, identity service.ConfidenceFingerprintIdentity, now time.Time, interval time.Duration) (*service.ConfidenceFingerprintAttempt, error) {
	if keyID <= 0 || identity.Version != service.ConfidenceFingerprintIdentityVersion || identity.Fingerprint == "" {
		return nil, errors.New("invalid confidence fingerprint claim")
	}
	db, err := r.fingerprintDB()
	if err != nil {
		return nil, err
	}
	for range confidenceDistributionCASAttempts {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return nil, err
		}
		state, revision, err := readConfidenceFingerprintState(ctx, tx, keyID)
		if err != nil {
			_ = tx.Rollback()
			return nil, err
		}
		if interval > 0 && state != nil && (state.LastProbeAttemptAt().After(now.Add(-interval)) ||
			(state.Pending != nil && state.LeaseExpires.After(now))) {
			_ = tx.Rollback()
			return nil, nil
		}
		if isPreviousConfidenceFingerprintNumericBaseline(state, identity) {
			_ = tx.Rollback()
			return nil, nil
		}
		upgraded := upgradeConfidenceFingerprintNumericBaseline(state, identity)
		blocked := state != nil && state.Pending != nil && state.LeaseExpires.After(now)
		if blocked && !upgraded {
			_ = tx.Rollback()
			return nil, nil
		}
		if !stateIdentityMatches(state, identity) {
			nextSequence := int64(1)
			if state != nil && state.NextSequence > 0 {
				nextSequence = state.NextSequence
			}
			state, err = service.NewConfidenceFingerprintState(identity)
			if err != nil {
				_ = tx.Rollback()
				return nil, err
			}
			state.NextSequence = nextSequence
		}
		// Older series can omit the model component. The matching fingerprint
		// authenticates the current identity; fill only this missing scheduling
		// input when a new claim is actually persisted, preserving the series.
		if strings.TrimSpace(state.Components["model"]) == "" && strings.TrimSpace(identity.Model) != "" {
			if state.Components == nil {
				state.Components = make(map[string]string)
			}
			state.Components["model"] = identity.Model
		}
		var attempt *service.ConfidenceFingerprintAttempt
		if !blocked {
			attempt, err = state.Claim(now)
			if err != nil {
				_ = tx.Rollback()
				return nil, err
			}
		}
		changed, err := saveConfidenceFingerprintState(ctx, tx, keyID, revision, state, now)
		if err != nil {
			_ = tx.Rollback()
			return nil, err
		}
		if !changed {
			_ = tx.Rollback()
			continue
		}
		if err := tx.Commit(); err != nil {
			return nil, err
		}
		return attempt, nil
	}
	return nil, errors.New("confidence fingerprint claim contention")
}

func stateIdentityMatches(state *service.ConfidenceFingerprintState, identity service.ConfidenceFingerprintIdentity) bool {
	if state == nil || state.Fingerprint != identity.Fingerprint || state.PolicyVersion != service.ConfidenceFingerprintPolicyVersion {
		return false
	}
	return true
}

func upgradeConfidenceFingerprintNumericBaseline(state *service.ConfidenceFingerprintState, identity service.ConfidenceFingerprintIdentity) bool {
	if state == nil || state.Fingerprint == identity.Fingerprint || state.PolicyVersion != service.ConfidenceFingerprintPolicyVersion ||
		!confidenceFingerprintOnlyNumericBaselineChanged(state, identity.Components) {
		return false
	}
	if isPreviousConfidenceFingerprintNumericBaseline(state, identity) {
		return false
	}

	keptSamples := make([]service.ConfidenceFingerprintSample, 0, len(state.Samples))
	for _, sample := range state.Samples {
		if sample.Method != confidenceFingerprintNumericMethod {
			keptSamples = append(keptSamples, sample)
		}
	}
	state.Samples = keptSamples
	delete(state.MethodSequences, confidenceFingerprintNumericMethod)
	if state.LastProtocolEvidence != nil {
		state.LastProtocolEvidence.Evidence.Numbers = nil
	}
	if state.Pending != nil && state.Pending.Method == confidenceFingerprintNumericMethod {
		state.Pending = nil
		state.LeaseExpires = time.Time{}
	}
	// Keep the old fingerprint for attempts claimed before this upgrade.
	components := maps.Clone(identity.Components)
	components[confidenceFingerprintNumericBaselineUpgradeFrom] = state.Fingerprint
	state.Components = components
	state.Fingerprint = identity.Fingerprint
	return true
}

func isPreviousConfidenceFingerprintNumericBaseline(state *service.ConfidenceFingerprintState, identity service.ConfidenceFingerprintIdentity) bool {
	return state != nil && identity.Fingerprint != "" &&
		state.Components[confidenceFingerprintNumericBaselineUpgradeFrom] == identity.Fingerprint
}

func confidenceFingerprintOnlyNumericBaselineChanged(state *service.ConfidenceFingerprintState, next map[string]string) bool {
	current := state.Components
	currentNumeric := current[confidenceFingerprintNumericBaselineKey]
	nextNumeric := next[confidenceFingerprintNumericBaselineKey]
	if nextNumeric == "" || currentNumeric == nextNumeric {
		return false
	}
	// The aggregate baseline is derived from the two method versions.
	const behavior = "baseline_chanshui_behavioral"
	if current[confidenceFingerprintBaselineKey] != joinedConfidenceFingerprintBaselines(current[behavior], currentNumeric) ||
		next[confidenceFingerprintBaselineKey] != joinedConfidenceFingerprintBaselines(next[behavior], nextNumeric) {
		return false
	}
	currentOther := confidenceFingerprintNonNumericComponents(current)
	nextOther := confidenceFingerprintNonNumericComponents(next)
	if currentNumeric == "" && current[behavior] == "" && next[behavior] == "" &&
		len(state.Samples) == 0 && len(state.MethodSequences) == 0 &&
		current["challenge"] == "health-structure-v1" && next["challenge"] == "reference-probe-suite-v1" &&
		current["normalization"] == "response-shape-v1" && next["normalization"] == "reference-feature-v1" {
		// The first reference method changes the suite and feature versions.
		// Protocol evidence still describes the same request identity.
		currentOther["challenge"] = next["challenge"]
		currentOther["normalization"] = next["normalization"]
	}
	return maps.Equal(currentOther, nextOther)
}

func joinedConfidenceFingerprintBaselines(behavior, numeric string) string {
	if behavior == "" || numeric == "" {
		return behavior + numeric
	}
	return behavior + "+" + numeric
}

func confidenceFingerprintNonNumericComponents(components map[string]string) map[string]string {
	out := maps.Clone(components)
	delete(out, confidenceFingerprintBaselineKey)
	delete(out, confidenceFingerprintNumericBaselineKey)
	delete(out, confidenceFingerprintNumericBaselineUpgradeFrom)
	return out
}

func (r *upstreamConfigRepository) FinishConfidenceFingerprint(ctx context.Context, keyID int64, attempt *service.ConfidenceFingerprintAttempt, identity service.ConfidenceFingerprintIdentity, evidence service.ConfidenceFingerprintEvidence, now time.Time) error {
	if keyID <= 0 || attempt == nil || identity.Version != service.ConfidenceFingerprintIdentityVersion || identity.Fingerprint == "" {
		return errors.New("confidence fingerprint finish is incomplete")
	}
	db, err := r.fingerprintDB()
	if err != nil {
		return err
	}
	for range confidenceDistributionCASAttempts {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return err
		}
		state, revision, err := readConfidenceFingerprintState(ctx, tx, keyID)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		if state == nil {
			_ = tx.Rollback()
			return errors.New("confidence fingerprint state missing")
		}
		priorIdentity := isPreviousConfidenceFingerprintNumericBaseline(state, identity)
		upgraded := upgradeConfidenceFingerprintNumericBaseline(state, identity)
		if (priorIdentity || upgraded) && attempt.Method == confidenceFingerprintNumericMethod {
			_ = tx.Rollback()
			return errors.New("confidence fingerprint numeric baseline changed during probe")
		}
		if err := state.Finish(attempt, evidence, now); err != nil {
			_ = tx.Rollback()
			return err
		}
		if !stateIdentityMatches(state, identity) && !priorIdentity {
			nextSequence := state.NextSequence
			state, err = service.NewConfidenceFingerprintState(identity)
			if err != nil {
				_ = tx.Rollback()
				return err
			}
			state.NextSequence = nextSequence
			if err := state.RecordEvidence(attempt.Method, attempt.ObservedAt, evidence); err != nil {
				_ = tx.Rollback()
				return err
			}
		}
		changed, err := saveConfidenceFingerprintState(ctx, tx, keyID, revision, state, now)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		if !changed {
			_ = tx.Rollback()
			continue
		}
		return tx.Commit()
	}
	return errors.New("confidence fingerprint completion contention")
}

func (r *upstreamConfigRepository) RecordConfidenceFingerprintSample(ctx context.Context, keyID int64, identity service.ConfidenceFingerprintIdentity, method string, evidence service.ConfidenceFingerprintEvidence, now time.Time) error {
	if keyID <= 0 || identity.Version != service.ConfidenceFingerprintIdentityVersion || identity.Fingerprint == "" {
		return errors.New("invalid confidence fingerprint sample")
	}
	db, err := r.fingerprintDB()
	if err != nil {
		return err
	}
	for range confidenceDistributionCASAttempts {
		tx, err := db.BeginTx(ctx, nil)
		if err != nil {
			return err
		}
		state, revision, err := readConfidenceFingerprintState(ctx, tx, keyID)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		if isPreviousConfidenceFingerprintNumericBaseline(state, identity) {
			_ = tx.Rollback()
			return errors.New("confidence fingerprint numeric baseline is stale")
		}
		upgradeConfidenceFingerprintNumericBaseline(state, identity)
		if !stateIdentityMatches(state, identity) {
			state, err = service.NewConfidenceFingerprintState(identity)
			if err != nil {
				_ = tx.Rollback()
				return err
			}
		}
		if state.Pending != nil && state.LeaseExpires.After(now) {
			_ = tx.Rollback()
			return errors.New("confidence fingerprint sample conflicts with pending claim")
		}
		if method != "protocol" {
			_ = tx.Rollback()
			return errors.New("invalid unclaimed confidence fingerprint sample method")
		}
		state.SamplingPolicyVersion = service.ConfidenceFingerprintSamplingPolicyVersion
		if err := state.RecordEvidence(method, now, evidence); err != nil {
			_ = tx.Rollback()
			return err
		}
		changed, err := saveConfidenceFingerprintState(ctx, tx, keyID, revision, state, now)
		if err != nil {
			_ = tx.Rollback()
			return err
		}
		if !changed {
			_ = tx.Rollback()
			continue
		}
		return tx.Commit()
	}
	return errors.New("confidence fingerprint sample contention")
}

func (r *upstreamConfigRepository) LoadConfidenceFingerprints(ctx context.Context, identities map[int64]service.ConfidenceFingerprintIdentity) (map[int64]service.ConfidenceFingerprintReadResult, error) {
	keyIDs := make([]int64, 0, len(identities))
	for keyID := range identities {
		keyIDs = append(keyIDs, keyID)
	}
	out, err := r.loadConfidenceFingerprintStates(ctx, keyIDs)
	if err != nil {
		return nil, err
	}
	for keyID, read := range out {
		read.State = confidenceFingerprintStateForRead(read.State, identities[keyID])
		out[keyID] = read
	}
	return out, nil
}

func (r *upstreamConfigRepository) LoadConfidenceProbeSchedule(ctx context.Context, keyIDs []int64) (map[int64]service.ConfidenceProbeSchedule, error) {
	states, err := r.loadConfidenceFingerprintStates(ctx, keyIDs)
	if err != nil {
		return nil, err
	}
	schedule := make(map[int64]service.ConfidenceProbeSchedule, len(states))
	for keyID, read := range states {
		entry := service.ConfidenceProbeSchedule{Err: read.Err}
		if read.State != nil {
			entry.LastAttempt = read.State.LastProbeAttemptAt()
			if read.State.Pending != nil {
				entry.LeaseExpires = read.State.LeaseExpires
			}
		}
		schedule[keyID] = entry
	}
	return schedule, nil
}

func (r *upstreamConfigRepository) loadConfidenceFingerprintStates(ctx context.Context, keyIDs []int64) (map[int64]service.ConfidenceFingerprintReadResult, error) {
	out := make(map[int64]service.ConfidenceFingerprintReadResult, len(keyIDs))
	if len(keyIDs) == 0 {
		return out, nil
	}
	db, err := r.fingerprintDB()
	if err != nil {
		return nil, err
	}
	query := `SELECT upstream_key_id,state_json FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=ANY($1)`
	var rows *sql.Rows
	if driver, ok := r.client.Driver().(*entsql.Driver); ok && driver.Dialect() == dialect.SQLite {
		for _, keyID := range keyIDs {
			var raw []byte
			err := db.QueryRowContext(ctx, `SELECT state_json FROM upstream_confidence_fingerprint_states WHERE upstream_key_id=?`, keyID).Scan(&raw)
			if errors.Is(err, sql.ErrNoRows) {
				out[keyID] = service.ConfidenceFingerprintReadResult{}
				continue
			}
			if err != nil {
				out[keyID] = service.ConfidenceFingerprintReadResult{Err: err}
				continue
			}
			state := new(service.ConfidenceFingerprintState)
			decodeErr := json.Unmarshal(raw, state)
			if decodeErr == nil {
				decodeErr = state.Validate()
			}
			if decodeErr != nil {
				out[keyID] = service.ConfidenceFingerprintReadResult{Err: decodeErr}
				continue
			}
			out[keyID] = service.ConfidenceFingerprintReadResult{State: state}
		}
		return out, nil
	}
	rows, err = db.QueryContext(ctx, query, pq.Array(keyIDs))
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var keyID int64
		var raw []byte
		if err := rows.Scan(&keyID, &raw); err != nil {
			return nil, err
		}
		state := new(service.ConfidenceFingerprintState)
		decodeErr := json.Unmarshal(raw, state)
		if decodeErr == nil {
			decodeErr = state.Validate()
		}
		if decodeErr != nil {
			out[keyID] = service.ConfidenceFingerprintReadResult{Err: decodeErr}
			continue
		}
		out[keyID] = service.ConfidenceFingerprintReadResult{State: state}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return out, nil
}

func confidenceFingerprintStateForRead(state *service.ConfidenceFingerprintState, identity service.ConfidenceFingerprintIdentity) *service.ConfidenceFingerprintState {
	if stateIdentityMatches(state, identity) || upgradeConfidenceFingerprintNumericBaseline(state, identity) {
		return state
	}
	return nil
}
