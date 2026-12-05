package service

import (
	"context"
	"errors"
	"log/slog"
	"sort"
	"sync"
	"time"
)

const (
	upstreamConfidenceProbeTick          = 30 * time.Second
	upstreamConfidenceProbeBudget        = 2
	upstreamConfidenceProbePersistBudget = 8 * time.Second
)

type ConfidenceProbeSchedule struct {
	LastAttempt  time.Time
	LeaseExpires time.Time
	Err          error
}

func (entry ConfidenceProbeSchedule) due(now time.Time, interval time.Duration) bool {
	return entry.Err == nil && !entry.LeaseExpires.After(now) && !entry.LastAttempt.After(now.Add(-interval))
}

type upstreamConfidenceProbeRepository interface {
	ConfidenceFingerprintRepository
	LoadConfidenceProbeSchedule(context.Context, []int64) (map[int64]ConfidenceProbeSchedule, error)
	ClaimDueConfidenceFingerprint(context.Context, int64, ConfidenceFingerprintIdentity, time.Time, time.Duration) (*ConfidenceFingerprintAttempt, error)
}

type upstreamConfidenceProbeProvider interface {
	listDueConfidenceProbeKeys(context.Context, time.Time, int) ([]int64, error)
	probeDueConfidenceKey(context.Context, int64) error
}

type UpstreamConfidenceProbeRunner struct {
	provider upstreamConfidenceProbeProvider
	interval time.Duration
	mu       sync.Mutex
	cancel   context.CancelFunc
	done     chan struct{}
	stopped  bool
}

func (r *UpstreamConfidenceProbeRunner) Start(ctx context.Context) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.done != nil || r.stopped || r.provider == nil {
		return
	}
	runCtx, cancel := context.WithCancel(ctx)
	r.cancel, r.done = cancel, make(chan struct{})
	go r.loop(runCtx)
}

func (r *UpstreamConfidenceProbeRunner) Stop() {
	r.mu.Lock()
	r.stopped = true
	cancel, done := r.cancel, r.done
	r.mu.Unlock()
	if cancel != nil {
		cancel()
		<-done
	}
}

func (r *UpstreamConfidenceProbeRunner) loop(ctx context.Context) {
	defer close(r.done)
	ticker := time.NewTicker(r.interval)
	defer ticker.Stop()
	startCycle := func() <-chan struct{} {
		done := make(chan struct{})
		go func() {
			defer close(done)
			r.runCycle(ctx)
		}()
		return done
	}
	cycle := startCycle()
	for {
		select {
		case <-ctx.Done():
			<-cycle
			return
		case <-ticker.C:
			select {
			case <-cycle:
				cycle = startCycle()
			default:
			}
		}
	}
}

func (r *UpstreamConfidenceProbeRunner) runCycle(ctx context.Context) {
	selectCtx, cancel := context.WithTimeout(ctx, upstreamConfidenceProbeTick)
	ids, err := r.provider.listDueConfidenceProbeKeys(selectCtx, time.Now().UTC(), upstreamConfidenceProbeBudget)
	cancel()
	if err != nil {
		if ctx.Err() == nil {
			slog.Warn("upstream confidence probe selection failed", "error", err)
		}
		return
	}
	if len(ids) > upstreamConfidenceProbeBudget {
		ids = ids[:upstreamConfidenceProbeBudget]
	}
	var wg sync.WaitGroup
	for _, id := range ids {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if err := r.provider.probeDueConfidenceKey(ctx, id); err != nil && ctx.Err() == nil {
				slog.Warn("upstream confidence probe could not be recorded", "upstream_key_id", id, "error", err)
			}
		}()
	}
	wg.Wait()
}

func confidenceKeyObservable(key *UpstreamKey) bool {
	if !upstreamKeyIsActive(key) || key.BoundAccountCount != 1 {
		return false
	}
	item := GlobalUpstreamHealthRegistry().Snapshot(key.ID)
	applyPersistedObservationPreference(&item, *key)
	return item.ObservationEnabled && item.Status != UpstreamHealthDisabled
}

func (s *UpstreamConfigService) listDueConfidenceProbeKeys(ctx context.Context, now time.Time, limit int) ([]int64, error) {
	repo, ready := s.repo.(upstreamConfidenceProbeRepository)
	keysRepo, keysReady := s.repo.(upstreamKeyHealthRepository)
	bindings, bindingsReady := s.accountRepo.(upstreamAccountBindingsBatchLister)
	if !ready || !keysReady || !bindingsReady || s.accountProber == nil || limit <= 0 {
		return nil, nil
	}
	models, err := s.GetProbeModels(ctx)
	if err != nil {
		return nil, err
	}
	intervals := s.effectiveProbeIntervals(ctx)
	keys, err := keysRepo.ListAllKeysForHealth(ctx)
	if err != nil {
		return nil, err
	}
	ids := make([]int64, 0, len(keys))
	for _, key := range keys {
		if key.ID > 0 && confidenceKeyObservable(&key) {
			ids = append(ids, key.ID)
		}
	}
	if len(ids) == 0 {
		return nil, nil
	}
	accounts, err := bindings.ListByUpstreamKeyIDs(ctx, ids)
	if err != nil {
		return nil, err
	}
	accountsByID := make(map[int64][]*Account, len(ids))
	for i := range accounts {
		account := &accounts[i]
		if account.UpstreamKeyID != nil {
			id := *account.UpstreamKeyID
			accountsByID[id] = append(accountsByID[id], account)
		}
	}
	eligible := ids[:0]
	for _, id := range ids {
		bound := accountsByID[id]
		if len(bound) == 1 {
			account := bound[0]
			identity, _, _, _ := resolveUpstreamConfidenceProbe(account, models.ModelFor(account.Platform))
			if identity.Fingerprint != "" {
				eligible = append(eligible, id)
			}
		}
	}
	schedule, err := repo.LoadConfidenceProbeSchedule(ctx, eligible)
	if err != nil {
		return nil, err
	}
	due := eligible[:0]
	for _, id := range eligible {
		entry := schedule[id]
		if entry.due(now, intervals.forPlatform(accountsByID[id][0].Platform)) {
			due = append(due, id)
		} else if entry.Err != nil {
			slog.Warn("upstream confidence probe schedule unavailable", "upstream_key_id", id)
		}
	}
	sort.Slice(due, func(i, j int) bool {
		left, right := schedule[due[i]].LastAttempt, schedule[due[j]].LastAttempt
		if left.Equal(right) {
			return due[i] < due[j]
		}
		return left.Before(right)
	})
	if len(due) > limit {
		due = due[:limit]
	}
	return due, nil
}

func (s *UpstreamConfigService) probeDueConfidenceKey(ctx context.Context, keyID int64) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	repo, ready := s.repo.(upstreamConfidenceProbeRepository)
	bindings, bindingsReady := s.accountRepo.(upstreamAccountBindingLister)
	if !ready || !bindingsReady || s.accountProber == nil {
		return nil
	}
	prepareCtx, cancel := context.WithTimeout(ctx, upstreamConfidenceProbePersistBudget)
	defer cancel()
	key, err := s.repo.GetKeyByID(prepareCtx, keyID)
	if errors.Is(err, ErrUpstreamKeyNotFound) {
		return nil
	}
	if err != nil || !confidenceKeyObservable(key) {
		return err
	}
	accounts, err := bindings.ListByUpstreamKeyID(prepareCtx, keyID)
	if err != nil || len(accounts) != 1 {
		return err
	}
	account := &accounts[0]
	models, err := s.GetProbeModels(prepareCtx)
	if err != nil {
		return err
	}
	model := models.ModelFor(account.Platform)
	identity, protocol, distribution, _ := resolveUpstreamConfidenceProbe(account, model)
	if identity.Fingerprint == "" {
		return nil
	}
	seconds := DefaultUpstreamConfidenceProbeTimeoutSeconds
	if s.settingService != nil {
		seconds, err = s.settingService.GetUpstreamConfidenceProbeTimeoutSeconds(prepareCtx)
		if err != nil {
			return err
		}
	}
	interval := s.effectiveProbeIntervals(prepareCtx).forPlatform(account.Platform)
	attempt, err := repo.ClaimDueConfidenceFingerprint(prepareCtx, keyID, identity, time.Now().UTC(), interval)
	if err != nil || attempt == nil {
		return err
	}
	cancel()
	return s.runClaimedConfidenceProbe(ctx, repo, keyID, account, model, identity, protocol, distribution, attempt, time.Duration(seconds)*time.Second)
}

func (s *UpstreamConfigService) runClaimedConfidenceProbe(ctx context.Context, repo upstreamConfidenceProbeRepository, keyID int64, account *Account, model string, identity ConfidenceFingerprintIdentity, protocol string, distribution bool, attempt *ConfidenceFingerprintAttempt, timeout time.Duration) error {
	ctxWithScope := WithOperationalCostScope(ctx, OperationalCostScope{Source: OperationalCostSourceConfidenceProbe, Account: account, Model: identity.Model, Protocol: protocol})
	probeCtx, cancel := context.WithTimeout(ctxWithScope, timeout)
	probeCtx = withUpstreamConfidenceProtocol(probeCtx, protocol)
	probeCtx = context.WithValue(probeCtx, confidenceFingerprintAttemptContextKey{}, attempt)
	var collector UpstreamConfidenceDistributionRepository
	canDispatch := isReferenceFingerprintMethod(attempt.Method)
	if attempt.Method == "distribution" && distribution {
		collector, canDispatch = s.repo.(UpstreamConfidenceDistributionRepository)
		if canDispatch {
			probeCtx = context.WithValue(probeCtx, distributionProbeModelContextKey{}, model)
			probeCtx = context.WithValue(probeCtx, distributionProbeContextKey{}, distributionProbeClaim(func(claimCtx context.Context, claimed ConfidenceDistributionIdentity) (*DistributionAttempt, error) {
				return collector.ClaimConfidenceDistribution(claimCtx, keyID, claimed, time.Now().UTC())
			}))
		}
	}
	result := UpstreamHealthProbeResult{Model: identity.Model, Protocol: protocol, Reason: "probe_not_dispatched"}
	var probeErr error
	if canDispatch && probeCtx.Err() == nil {
		result, probeErr = s.accountProber.RunUpstreamHealthProbe(probeCtx, account, model)
		if errors.Is(probeErr, errDistributionProbeBusy) {
			result.Reason = "probe_not_dispatched"
		}
	} else if probeCtx.Err() != nil {
		result.Result, result.Reason = "cancelled", "probe_cancelled"
	}
	cancel()

	persistCtx, persistCancel := context.WithTimeout(context.WithoutCancel(ctx), upstreamConfidenceProbePersistBudget)
	defer persistCancel()
	if probeErr == nil && result.Result == "success" &&
		(result.Protocol != protocol || canonicalConfidenceModel(result.Model) != canonicalConfidenceModel(identity.Model)) {
		result.Result, result.Reason = "invalid_response", "probe_identity_mismatch"
	}
	observation := confidenceProbeObservation(result, probeErr)
	evidence := confidenceFingerprintEvidenceFromProbe(result, protocol)
	evidence.Observation = &observation
	if result.Reason == "probe_not_dispatched" {
		evidence.ProtocolReason = result.Reason
	}
	if isReferenceFingerprintMethod(attempt.Method) && attempt.MethodSequence > 0 {
		evidence.ChallengeIndex = int((attempt.MethodSequence - 1) % 3)
	}
	addReferenceFingerprintPayload(&evidence, attempt, result.probeResponseText)
	var sampleValid bool
	switch attempt.Method {
	case "chanshui_behavioral":
		sampleValid = len(evidence.Feature) > 0
	case "modeltrace_numeric":
		sampleValid = len(evidence.Numbers) > 0
	case "distribution":
		sampleValid = result.distributionSample.Valid && probeErr == nil && result.Result == "success"
	}
	observation.SampleValid = &sampleValid

	var distributionErr error
	if result.distributionAttempt != nil && collector != nil {
		sample := result.distributionSample
		if result.Result != "success" || probeErr != nil {
			sample.Answer, sample.Valid, sample.Reason = "", false, observation.Reason
		}
		sample.Observation = &observation
		_, _, distributionErr = collector.FinishConfidenceDistribution(persistCtx, keyID, result.distributionAttempt, sample, time.Now().UTC())
	}
	fingerprintErr := repo.FinishConfidenceFingerprint(persistCtx, keyID, attempt, identity, evidence, time.Now().UTC())
	slog.Info("upstream confidence probe completed", "upstream_key_id", keyID, "account_id", account.ID,
		"model", identity.Model, "protocol", protocol, "method", attempt.Method, "challenge_index", evidence.ChallengeIndex,
		"sequence", attempt.Sequence, "http_status", confidenceProbeLogValue(observation.HTTPStatus), "ttft_ms", confidenceProbeLogValue(observation.TTFTMs),
		"duration_ms", confidenceProbeLogValue(observation.DurationMs), "phase", observation.Phase, "result", observation.Result,
		"reason", observation.Reason, "sample_valid", sampleValid, "numeric_count", len(evidence.Numbers), "timeout_seconds", int(timeout/time.Second),
		"persisted", distributionErr == nil && fingerprintErr == nil)
	return errors.Join(distributionErr, fingerprintErr)
}

func confidenceProbeLogValue[T int | int64](value *T) any {
	if value == nil {
		return nil
	}
	return *value
}

func confidenceProbeObservation(result UpstreamHealthProbeResult, err error) ConfidenceProbeObservation {
	observation := ConfidenceProbeObservation{
		HTTPStatus: result.HTTPStatus, TTFTMs: result.TTFTMs, DurationMs: result.DurationMs,
		Result: result.Result, Reason: result.Reason,
	}
	switch {
	case err == nil && result.Result == "success":
		observation.Phase = "complete"
	case result.Reason == "probe_not_dispatched" || result.DurationMs == nil && result.HTTPStatus == nil:
		observation.Phase = "before_request"
	case result.HTTPStatus == nil:
		observation.Phase = "response_headers"
	case *result.HTTPStatus < 200 || *result.HTTPStatus >= 300:
		observation.Phase = "http_status"
	case result.TTFTMs == nil:
		observation.Phase = "before_first_token"
	default:
		observation.Phase = "after_first_token"
	}
	if errors.Is(err, context.DeadlineExceeded) {
		observation.Result, observation.Reason = "timeout", "probe_timeout"
	} else if errors.Is(err, context.Canceled) {
		observation.Result, observation.Reason = "cancelled", "probe_cancelled"
	}
	if observation.Result == "" {
		observation.Result = "failed"
	}
	if observation.Reason == "" && observation.Phase != "complete" {
		observation.Reason = "request_failed"
	}
	return observation
}
