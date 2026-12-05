package service

import (
	"context"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"golang.org/x/sync/singleflight"
)

const (
	defaultUpstreamHealthProbeInterval    = 30 * time.Second
	defaultUpstreamHealthProbeBudget      = 20
	defaultUpstreamHealthProbeConcurrency = 4
)

// UpstreamHealthProbeProvider is the small seam used by the background runner.
// It intentionally does not depend on account scheduling state: active probes
// are allowed to run even when a derived account is paused or unschedulable.
type UpstreamHealthProbeProvider interface {
	ListDueHealthProbeKeyIDs(ctx context.Context, now time.Time, limit int) ([]int64, error)
	ProbeKey(ctx context.Context, keyID int64) (UpstreamHealthSnapshot, error)
}

// UpstreamHealthDueProbeProvider is optionally implemented by providers that
// can perform a final freshness check immediately before dispatching a
// background probe. Manual ProbeKey calls remain forceful and bypass this
// background-only guard.
type UpstreamHealthDueProbeProvider interface {
	ProbeDueKey(ctx context.Context, keyID int64) (UpstreamHealthSnapshot, error)
}

// UpstreamHealthProbeRunner runs bounded, best-effort probes. A runner is
// safe to start more than once; only the first Start call creates the loop.
type UpstreamHealthProbeRunner struct {
	provider    UpstreamHealthProbeProvider
	interval    time.Duration
	budget      int
	concurrency int
	startOnce   sync.Once
	stopOnce    sync.Once
	cancel      context.CancelFunc
	probeGroup  singleflight.Group
}

func NewUpstreamHealthProbeRunner(provider UpstreamHealthProbeProvider, interval time.Duration, budget, concurrency int) *UpstreamHealthProbeRunner {
	if interval <= 0 {
		interval = defaultUpstreamHealthProbeInterval
	}
	if budget <= 0 {
		budget = defaultUpstreamHealthProbeBudget
	}
	if concurrency <= 0 {
		concurrency = defaultUpstreamHealthProbeConcurrency
	}
	if concurrency > budget {
		concurrency = budget
	}
	return &UpstreamHealthProbeRunner{provider: provider, interval: interval, budget: budget, concurrency: concurrency}
}

func (r *UpstreamHealthProbeRunner) Start(ctx context.Context) {
	if r == nil || r.provider == nil {
		return
	}
	r.startOnce.Do(func() {
		if ctx == nil {
			ctx = context.Background()
		}
		runCtx, cancel := context.WithCancel(ctx)
		r.cancel = cancel
		go r.loop(runCtx)
	})
}

func (r *UpstreamHealthProbeRunner) Stop() {
	if r == nil {
		return
	}
	r.stopOnce.Do(func() {
		if r.cancel != nil {
			r.cancel()
		}
	})
}

func (r *UpstreamHealthProbeRunner) loop(ctx context.Context) {
	if err := r.RunOnce(ctx); err != nil && ctx.Err() == nil {
		// A failed cycle is intentionally not retried immediately; the next
		// ticker interval provides the fixed probe budget and natural backoff.
	}
	ticker := time.NewTicker(r.interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			_ = r.RunOnce(ctx)
		}
	}
}

func (r *UpstreamHealthProbeRunner) RunOnce(ctx context.Context) error {
	if r == nil || r.provider == nil {
		return nil
	}
	ids, err := r.provider.ListDueHealthProbeKeyIDs(ctx, time.Now().UTC(), r.budget)
	if err != nil {
		return err
	}
	if len(ids) > r.budget {
		ids = ids[:r.budget]
	}
	if len(ids) == 0 {
		return nil
	}
	workers := r.concurrency
	if workers > len(ids) {
		workers = len(ids)
	}
	jobs := make(chan int64)
	var wg sync.WaitGroup
	var firstErr error
	var errMu sync.Mutex
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				select {
				case <-ctx.Done():
					return
				case id, ok := <-jobs:
					if !ok {
						return
					}
					var probeErr error
					if dueProvider, ok := r.provider.(UpstreamHealthDueProbeProvider); ok {
						_, probeErr = r.ProbeDueKey(ctx, id, dueProvider)
					} else {
						_, probeErr = r.ProbeKey(ctx, id)
					}
					if probeErr != nil {
						errMu.Lock()
						if firstErr == nil {
							firstErr = probeErr
						}
						errMu.Unlock()
					}
				}
			}
		}()
	}
sendJobs:
	for _, id := range ids {
		select {
		case <-ctx.Done():
			break sendJobs
		case jobs <- id:
		}
	}
	close(jobs)
	wg.Wait()
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return firstErr
}

func (r *UpstreamHealthProbeRunner) ProbeDueKey(ctx context.Context, keyID int64, provider UpstreamHealthDueProbeProvider) (UpstreamHealthSnapshot, error) {
	if provider == nil {
		return UpstreamHealthSnapshot{}, fmt.Errorf("invalid upstream health due probe provider")
	}
	result := r.probeGroup.DoChan("due:"+strconv.FormatInt(keyID, 10), func() (any, error) {
		return provider.ProbeDueKey(ctx, keyID)
	})
	select {
	case output := <-result:
		if output.Err != nil {
			return UpstreamHealthSnapshot{}, output.Err
		}
		item, ok := output.Val.(UpstreamHealthSnapshot)
		if !ok {
			return UpstreamHealthSnapshot{}, fmt.Errorf("invalid upstream health due probe result")
		}
		return item, nil
	case <-ctx.Done():
		return UpstreamHealthSnapshot{}, ctx.Err()
	}
}

// ProbeKey delegates through the provider. The service provider already
// singleflights requests; the runner remains a transparent seam for future
// providers and tests.
func (r *UpstreamHealthProbeRunner) ProbeKey(ctx context.Context, keyID int64) (UpstreamHealthSnapshot, error) {
	result := r.probeGroup.DoChan(strconv.FormatInt(keyID, 10), func() (any, error) {
		return r.provider.ProbeKey(ctx, keyID)
	})
	select {
	case output := <-result:
		if output.Err != nil {
			return UpstreamHealthSnapshot{}, output.Err
		}
		item, ok := output.Val.(UpstreamHealthSnapshot)
		if !ok {
			return UpstreamHealthSnapshot{}, fmt.Errorf("invalid upstream health probe result")
		}
		return item, nil
	case <-ctx.Done():
		return UpstreamHealthSnapshot{}, ctx.Err()
	}
}

// ListDueHealthProbeKeyIDs returns active, observing keys whose last probe is
// older than the current configured freshness window. It is deterministic for
// a given settings snapshot.
func (s *UpstreamConfigService) ListDueHealthProbeKeyIDs(ctx context.Context, now time.Time, limit int) ([]int64, error) {
	if limit <= 0 {
		limit = defaultUpstreamHealthProbeBudget
	}
	repo, ok := s.repo.(upstreamKeyHealthRepository)
	if !ok {
		return nil, nil
	}
	keys, err := repo.ListAllKeysForHealth(ctx)
	if err != nil {
		return nil, err
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	intervals := s.effectiveProbeIntervals(ctx)
	type dueHealthProbeCandidate struct {
		id          int64
		lastProbeAt *time.Time
	}
	candidates := make([]dueHealthProbeCandidate, 0, len(keys))
	for _, key := range keys {
		if key.ID <= 0 || !upstreamKeyIsActive(&key) {
			continue
		}
		// A health probe requires exactly one effective account binding. Filter
		// invalid candidates before applying the bounded queue limit so orphaned
		// or conflicting keys cannot consume the entire probe budget forever.
		if key.BoundAccountCount != 1 {
			continue
		}
		item := GlobalUpstreamHealthRegistry().Snapshot(key.ID)
		// The persisted column is authoritative even when the in-memory
		// registry was rebuilt after a restart or a key was restored.
		if key.ObservationEnabledKnown {
			applyPersistedObservationPreference(&item, key)
			item = normalizeUpstreamHealthSnapshot(item)
		}
		if !item.ObservationEnabled || item.Status == UpstreamHealthDisabled {
			continue
		}
		cutoff := now.Add(-intervals.forPlatform(key.BoundAccountPlatform))
		if item.LastProbeAt != nil && item.LastProbeAt.After(cutoff) {
			continue
		}
		if hasRecentSuccessfulUpstreamTraffic(item, cutoff) {
			continue
		}
		candidates = append(candidates, dueHealthProbeCandidate{
			id:          key.ID,
			lastProbeAt: item.LastProbeAt,
		})
	}
	// Prefer keys that have never been probed, then the ones whose last probe
	// is oldest. Key ID is only a stable tie-breaker; sorting by ID first can
	// starve higher-ID keys when lower-ID keys repeatedly become due.
	sort.Slice(candidates, func(i, j int) bool {
		left, right := candidates[i], candidates[j]
		switch {
		case left.lastProbeAt == nil && right.lastProbeAt != nil:
			return true
		case left.lastProbeAt != nil && right.lastProbeAt == nil:
			return false
		case left.lastProbeAt != nil && right.lastProbeAt != nil && !left.lastProbeAt.Equal(*right.lastProbeAt):
			return left.lastProbeAt.Before(*right.lastProbeAt)
		default:
			return left.id < right.id
		}
	})
	if len(candidates) > limit {
		candidates = candidates[:limit]
	}
	ids := make([]int64, 0, len(candidates))
	for _, candidate := range candidates {
		ids = append(ids, candidate.id)
	}
	return ids, nil
}

func hasRecentSuccessfulUpstreamTraffic(item UpstreamHealthSnapshot, cutoff time.Time) bool {
	if item.LastEvidenceAt == nil || !item.LastEvidenceAt.After(cutoff) {
		return false
	}
	status, err := strconv.Atoi(item.LastTrafficStatus)
	return item.LastTrafficStatus == "success" || (err == nil && status >= 200 && status < 300)
}

type upstreamProbeIntervals struct {
	defaultInterval time.Duration
	byPlatform      map[string]int
}

func (i upstreamProbeIntervals) forPlatform(platform string) time.Duration {
	if seconds, ok := i.byPlatform[strings.ToLower(strings.TrimSpace(platform))]; ok {
		return time.Duration(seconds) * time.Second
	}
	return i.defaultInterval
}

func (s *UpstreamConfigService) effectiveProbeIntervals(ctx context.Context) upstreamProbeIntervals {
	seconds := int64(DefaultUpstreamProbeIntervalSeconds)
	var byPlatform map[string]int
	if s != nil {
		if cached := s.healthProbeIntervalSeconds.Load(); cached >= MinUpstreamProbeIntervalSeconds && cached <= MaxUpstreamProbeIntervalSeconds {
			seconds = cached
		}
		if cached := s.probeIntervalsByPlatform.Load(); cached != nil {
			byPlatform = *cached
		}
		if s.settingService != nil {
			if configured, err := s.settingService.GetUpstreamProbeIntervalSeconds(ctx); err == nil {
				seconds = int64(configured)
				s.healthProbeIntervalSeconds.Store(seconds)
			}
			if configured, err := s.settingService.GetUpstreamProbeIntervalsByPlatform(ctx); err == nil {
				byPlatform = configured
				s.probeIntervalsByPlatform.Store(&configured)
			}
		}
	}
	return upstreamProbeIntervals{defaultInterval: time.Duration(seconds) * time.Second, byPlatform: byPlatform}
}
