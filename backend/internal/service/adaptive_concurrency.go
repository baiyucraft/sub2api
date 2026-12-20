package service

import (
	"context"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/forkscheduling"
	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
)

type AdaptiveConcurrencyPolicy = forkscheduling.AdaptiveConcurrencyPolicy

type adaptiveConcurrencyContextKey struct{}

// One request can attempt several real targets. Feedback must identify the
// Redis generation at admission, even when it arrives after a long stream.
type adaptiveAdmissions struct {
	generations sync.Map // target key -> Redis generation (int64)
}

// WithAdaptiveConcurrency attaches the request's global switch before selection.
// Unmarked requests retain the ordinary admission and load-factor behavior.
func WithAdaptiveConcurrency(ctx context.Context, enabled bool) context.Context {
	if ctx == nil {
		ctx = context.Background()
	}
	if enabled == AdaptiveConcurrencyEnabled(ctx) {
		return ctx
	}
	var scope *adaptiveAdmissions
	if enabled {
		scope = &adaptiveAdmissions{}
	}
	return context.WithValue(ctx, adaptiveConcurrencyContextKey{}, scope)
}

func AdaptiveConcurrencyEnabled(ctx context.Context) bool {
	if ctx == nil {
		return false
	}
	scope, _ := ctx.Value(adaptiveConcurrencyContextKey{}).(*adaptiveAdmissions)
	return scope != nil
}

// A row timestamp fences stale Redis writers. It cannot change which slot a
// request holds when the pool and admission limits have stayed the same.
func sameAdmissionTarget(ctx context.Context, a, b ConcurrencyTarget) bool {
	if a.Kind != b.Kind || a.ID != b.ID || a.Limit != b.Limit {
		return false
	}
	return !AdaptiveConcurrencyEnabled(ctx) || (a.Adaptive.Ceiling == b.Adaptive.Ceiling && a.Adaptive.Start == b.Adaptive.Start)
}

// RecordAdaptiveConcurrencyAdmission is called only after successful atomic
// admission, never by a load read or a failed queue retry.
func RecordAdaptiveConcurrencyAdmission(ctx context.Context, target ConcurrencyTarget, generation int64) {
	if scope, _ := ctx.Value(adaptiveConcurrencyContextKey{}).(*adaptiveAdmissions); scope != nil {
		scope.generations.Store(target.Key(), generation)
	}
}

func hasAdaptiveConcurrency(ctx context.Context, accounts []AccountWithConcurrency) bool {
	if AdaptiveConcurrencyEnabled(ctx) {
		for _, a := range accounts {
			if a.Adaptive.Ceiling > 0 {
				return true
			}
		}
	}
	return false
}

func adaptiveConcurrencyPolicy(extra map[string]any, ceiling int, updatedAt time.Time) AdaptiveConcurrencyPolicy {
	enabled, start, valid := AdaptiveConcurrencyValues(extra)
	if ceiling <= 0 || !enabled || !valid {
		return AdaptiveConcurrencyPolicy{}
	}
	if start <= 0 || start > ceiling {
		start = ceiling
	}
	policy := AdaptiveConcurrencyPolicy{Ceiling: ceiling, Start: start}
	if !updatedAt.IsZero() {
		policy.Revision = updatedAt.UnixMicro()
	}
	return policy
}

// ApplyUpstreamConcurrency hydrates only the parent policy. A child key's
// extra, local concurrency, load factor and update timestamp have no authority
// over the shared pool.
func (a *Account) ApplyUpstreamConcurrency(cfg *UpstreamConfig) {
	resolved := ResolveUpstreamSchedulerConcurrency(cfg.Extra)
	a.UpstreamConcurrencyLimit = resolved.Limit
	a.UpstreamConcurrencySource = resolved.Source
	a.UpstreamConcurrencyUsesDefault = resolved.UsesDefault
	a.UpstreamConcurrencyUnlimited = resolved.Unlimited
	a.UpstreamConcurrencyOverride = resolved.Override

	// Use precisely the same ceiling as validation and snapshot invalidation.
	a.UpstreamAdaptiveConcurrency = adaptiveConcurrencyPolicy(cfg.Extra, UpstreamAdaptiveConcurrencyLimit(cfg.Extra), cfg.UpdatedAt)
}

// UpstreamConcurrencyAccount projects an upstream into a batch indexed by
// upstream ID, without requiring a particular key or exposing credentials.
func UpstreamConcurrencyAccount(cfg *UpstreamConfig) *Account {
	if cfg == nil || cfg.ID <= 0 {
		return nil
	}
	id := cfg.ID
	a := &Account{ID: id, UpstreamConfigID: &id}
	a.ApplyUpstreamConcurrency(cfg)
	return a
}

type adaptiveConcurrencyCache interface {
	ObserveAdaptiveConcurrency(context.Context, ConcurrencyTarget, int64, bool, bool) (*AdaptiveState, error)
	GetAdaptiveConcurrencyBatch(context.Context, []ConcurrencyTarget) (map[string]int, error)
}

// ObserveAdaptiveConcurrency records a completed attempt. Only the caller's
// explicit capacity overload verdict authorizes a reduction.
func (s *ConcurrencyService) ObserveAdaptiveConcurrency(ctx context.Context, a *Account, success, overload bool) *AdaptiveState {
	if s == nil || a == nil || !AdaptiveConcurrencyEnabled(ctx) {
		return nil
	}
	target := a.SchedulingConcurrencyTarget()
	return s.observeAdaptiveConcurrency(ctx, target, adaptiveAdmissionGeneration(ctx, target), success, overload)
}

func adaptiveAdmissionGeneration(ctx context.Context, target ConcurrencyTarget) int64 {
	if !AdaptiveConcurrencyEnabled(ctx) {
		return 0
	}
	scope := ctx.Value(adaptiveConcurrencyContextKey{}).(*adaptiveAdmissions)
	value, _ := scope.generations.Load(target.Key())
	generation, _ := value.(int64)
	return generation
}

func (s *ConcurrencyService) observeAdaptiveConcurrency(ctx context.Context, target ConcurrencyTarget, generation int64, success, overload bool) *AdaptiveState {
	cache, ok := s.cache.(adaptiveConcurrencyCache)
	if !ok || !AdaptiveConcurrencyEnabled(ctx) || target.Adaptive.Ceiling <= 0 || target.ID <= 0 || target.Limit <= 0 {
		return nil
	}
	opCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	event, err := cache.ObserveAdaptiveConcurrency(opCtx, target, generation, success, overload)
	if err != nil {
		logger.LegacyPrintf("service.concurrency", "adaptive observation failed for %s: %v", target.Key(), err)
	}
	return event
}

// AdaptiveConcurrencyBatch is a read-only projection by account ID, including
// the configured limits of disabled and unlimited pools. Redis misses fall
// back to the bounded starting value used by the next atomic admission.
func (s *ConcurrencyService) AdaptiveConcurrencyBatch(ctx context.Context, accounts []*Account) map[int64]int {
	result := make(map[int64]int, len(accounts))
	enabled := AdaptiveConcurrencyEnabled(ctx)
	targets := make([]ConcurrencyTarget, 0, len(accounts))
	for _, a := range accounts {
		if a == nil {
			continue
		}
		target := a.SchedulingConcurrencyTarget()
		result[a.ID] = target.Limit
		if enabled && target.Adaptive.Ceiling > 0 && target.ID > 0 && target.Limit > 0 {
			result[a.ID] = target.Adaptive.Start
			targets = append(targets, target)
		}
	}
	if s == nil || len(targets) == 0 {
		return result
	}
	cache, ok := s.cache.(adaptiveConcurrencyCache)
	if !ok {
		return result
	}
	readCtx, cancel := context.WithTimeout(ctx, accountLoadBatchFetchTimeout)
	defer cancel()
	limits, err := cache.GetAdaptiveConcurrencyBatch(readCtx, targets)
	if err != nil {
		logger.LegacyPrintf("service.concurrency", "adaptive batch read failed: %v", err)
		return result
	}
	for _, a := range accounts {
		if a == nil {
			continue
		}
		target := a.SchedulingConcurrencyTarget()
		if limit := limits[target.Key()]; limit > 0 && target.Adaptive.Ceiling > 0 {
			result[a.ID] = min(limit, target.Adaptive.Ceiling)
		}
	}
	return result
}
