package service

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/logger"
	gocache "github.com/patrickmn/go-cache"
	"golang.org/x/sync/singleflight"
)

type userGroupRateResolver struct {
	repo         UserGroupRateRepository
	cache        *gocache.Cache
	cacheTTL     time.Duration
	sf           *singleflight.Group
	logComponent string
	mu           sync.RWMutex
	epoch        uint64
}

const userGroupRateLoadTimeout = 3 * time.Second

var (
	ErrUserGroupRateIdentityMissing   = errors.New("user or group missing during rate lookup")
	errUserGroupRateLoadInvalidated   = errors.New("user group rate changed during lookup")
	errUserGroupRateReaderUnavailable = errors.New("user group rate reader unavailable")
)

// cachedUserGroupRate caches the persisted percentage rather than an effective
// multiplier. The effective value is recalculated from the caller's current
// group default so ordinary group-rate changes take effect immediately.
type cachedUserGroupRate struct {
	percent              float64
	legacyMultiplier     float64
	hasOverride          bool
	usesLegacyMultiplier bool
	identityConfirmed    bool
	pricing              *UserGroupRatePricing
	pricingDay           int64
}

func (e cachedUserGroupRate) resolve(groupDefaultMultiplier float64) (float64, bool) {
	resolved := e.resolvePricing(groupDefaultMultiplier)
	return resolved.Multiplier, resolved.ExplicitZero
}

func (e cachedUserGroupRate) resolvePricing(groupDefaultMultiplier float64) UserGroupRateResolution {
	if e.pricing != nil {
		return ResolveUserGroupRatePricing(groupDefaultMultiplier, *e.pricing)
	}
	if !e.hasOverride {
		return UserGroupRateResolution{Multiplier: groupDefaultMultiplier, Source: UserGroupRateSourceGroupDefault}
	}
	if e.usesLegacyMultiplier {
		return UserGroupRateResolution{Multiplier: e.legacyMultiplier, ExplicitZero: e.legacyMultiplier == 0, Source: UserGroupRateSourceManualGroup}
	}
	multiplier := groupDefaultMultiplier * e.percent / 100
	return UserGroupRateResolution{Multiplier: multiplier, ExplicitZero: e.percent == 0, Source: UserGroupRateSourceManualGroup}
}

// All request paths keep their own resolver instance (and therefore their own
// local cache).  Keep a small process-local registry so an administrative rate
// update can invalidate every instance immediately instead of waiting for the
// resolver TTL.  This is intentionally an in-process mechanism: each process
// receives the same admin operation through its normal cache invalidation
// path, while the resolver itself remains independent of the admin service.
var userGroupRateResolverRegistry sync.Map // map[*userGroupRateResolver]struct{}

func newUserGroupRateResolver(repo UserGroupRateRepository, cache *gocache.Cache, cacheTTL time.Duration, sf *singleflight.Group, logComponent string) *userGroupRateResolver {
	if cacheTTL <= 0 {
		cacheTTL = defaultUserGroupRateCacheTTL
	}
	if cache == nil {
		cache = gocache.New(cacheTTL, time.Minute)
	}
	if logComponent == "" {
		logComponent = "service.gateway"
	}
	if sf == nil {
		sf = &singleflight.Group{}
	}

	resolver := &userGroupRateResolver{
		repo:         repo,
		cache:        cache,
		cacheTTL:     cacheTTL,
		sf:           sf,
		logComponent: logComponent,
	}
	userGroupRateResolverRegistry.Store(resolver, struct{}{})
	return resolver
}

func (r *userGroupRateResolver) Resolve(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) float64 {
	multiplier, _ := r.ResolveWithExplicitZero(ctx, userID, groupID, groupDefaultMultiplier)
	return multiplier
}

// ResolveWithExplicitZero resolves a user's effective group multiplier and
// reports whether the stored value was explicitly zero. Both values come from
// the same cache/repository lookup so callers do not perform a second query.
func (r *userGroupRateResolver) ResolveWithExplicitZero(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) (float64, bool) {
	resolved := r.ResolveWithProvenance(ctx, userID, groupID, groupDefaultMultiplier)
	return resolved.Multiplier, resolved.ExplicitZero
}

func (r *userGroupRateResolver) ResolveWithProvenance(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) UserGroupRateResolution {
	if r == nil || userID <= 0 || groupID <= 0 {
		return UserGroupRateResolution{Multiplier: groupDefaultMultiplier, Source: UserGroupRateSourceGroupDefault}
	}
	rate, err := r.loadRate(ctx, userID, groupID)
	if err != nil {
		if err == errUserGroupRateReaderUnavailable {
			return UserGroupRateResolution{Multiplier: groupDefaultMultiplier, Source: UserGroupRateSourceGroupDefault}
		}
		userGroupRateCacheFallbackTotal.Add(1)
		logger.LegacyPrintf(r.logComponent, "get user group rate failed, fallback to group default: user=%d group=%d err=%v", userID, groupID, err)
		return UserGroupRateResolution{Multiplier: groupDefaultMultiplier, Source: UserGroupRateSourceGroupDefault}
	}
	return rate.resolvePricing(groupDefaultMultiplier)
}

// ResolveStrict allows the group default only after a successful rate lookup.
func (r *userGroupRateResolver) ResolveStrict(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) (float64, bool, error) {
	resolved, err := r.ResolveStrictDetailed(ctx, userID, groupID, groupDefaultMultiplier)
	return resolved.Multiplier, resolved.ExplicitZero, err
}

func (r *userGroupRateResolver) ResolveStrictDetailed(ctx context.Context, userID, groupID int64, groupDefaultMultiplier float64) (UserGroupRateResolution, error) {
	if userID <= 0 || groupID <= 0 {
		return UserGroupRateResolution{}, ErrUserGroupRateIdentityMissing
	}
	if r == nil {
		return UserGroupRateResolution{}, errUserGroupRateReaderUnavailable
	}
	rate, err := r.loadRate(ctx, userID, groupID)
	if err != nil {
		return UserGroupRateResolution{}, err
	}
	if !rate.hasOverride && !rate.identityConfirmed {
		return UserGroupRateResolution{}, errUserGroupRateReaderUnavailable
	}
	return rate.resolvePricing(groupDefaultMultiplier), nil
}

// Keep in-flight loads and cached activity decisions within one Beijing day.
func rateDiscountDay(t time.Time) int64 { return (t.Unix() + 8*3600) / 86400 }

func (r *userGroupRateResolver) loadRate(ctx context.Context, userID, groupID int64) (cachedUserGroupRate, error) {
	key := fmt.Sprintf("%d:%d", userID, groupID)
	for {
		if err := ctx.Err(); err != nil {
			return cachedUserGroupRate{}, err
		}
		// A generation separates post-invalidation lookups from an older in-flight
		// singleflight, and the same lock makes cache fill atomic with invalidation.
		r.mu.RLock()
		epoch := r.epoch
		day := rateDiscountDay(time.Now())
		rate, cached := r.getCachedRate(key)
		r.mu.RUnlock()
		if cached {
			return rate, nil
		}
		if r.repo == nil {
			return cachedUserGroupRate{}, errUserGroupRateReaderUnavailable
		}
		userGroupRateCacheMissTotal.Add(1)

		flightKey := fmt.Sprintf("%s@%d/%d", key, epoch, day)
		result := r.sf.DoChan(flightKey, func() (any, error) {
			r.mu.RLock()
			if r.epoch != epoch {
				r.mu.RUnlock()
				return nil, errUserGroupRateLoadInvalidated
			}
			rate, cached := r.getCachedRate(key)
			r.mu.RUnlock()
			if cached {
				return rate, nil
			}
			// The first waiter can leave without canceling this shared database lookup.
			loadCtx, cancel := context.WithTimeout(context.Background(), userGroupRateLoadTimeout)
			defer cancel()
			rate, err := r.readRate(loadCtx, userID, groupID)
			if err != nil {
				return nil, err
			}
			if err := loadCtx.Err(); err != nil {
				return nil, err
			}
			r.mu.RLock()
			defer r.mu.RUnlock()
			if r.epoch != epoch {
				return nil, errUserGroupRateLoadInvalidated
			}
			if rateDiscountDay(time.Now()) != day {
				return nil, errUserGroupRateLoadInvalidated
			}
			rate.pricingDay = day
			if r.cache != nil && (rate.pricing == nil || !rate.pricing.ActivityPending) {
				r.cache.Set(key, rate, r.cacheTTL)
			}
			return rate, nil
		})
		select {
		case <-ctx.Done():
			return cachedUserGroupRate{}, ctx.Err()
		case loaded := <-result:
			if loaded.Shared {
				userGroupRateCacheSFSharedTotal.Add(1)
			}
			if errors.Is(loaded.Err, errUserGroupRateLoadInvalidated) {
				continue
			}
			if loaded.Err != nil {
				return cachedUserGroupRate{}, loaded.Err
			}
			if err := ctx.Err(); err != nil {
				return cachedUserGroupRate{}, err
			}
			r.mu.RLock()
			current := r.epoch == epoch && rateDiscountDay(time.Now()) == day
			r.mu.RUnlock()
			if current {
				return loaded.Val.(cachedUserGroupRate), nil
			}
		}
	}
}

func (r *userGroupRateResolver) getCachedRate(key string) (cachedUserGroupRate, bool) {
	if r.cache == nil {
		return cachedUserGroupRate{}, false
	}
	value, found := r.cache.Get(key)
	if !found {
		return cachedUserGroupRate{}, false
	}
	switch rate := value.(type) {
	case cachedUserGroupRate:
		if rate.pricing != nil && rate.pricingDay != rateDiscountDay(time.Now()) {
			return cachedUserGroupRate{}, false
		}
		userGroupRateCacheHitTotal.Add(1)
		return rate, true
	case float64:
		// Compatibility with legacy in-process entries holding an effective rate.
		userGroupRateCacheHitTotal.Add(1)
		return cachedUserGroupRate{legacyMultiplier: rate, hasOverride: true, usesLegacyMultiplier: true}, true
	default:
		return cachedUserGroupRate{}, false
	}
}

func (r *userGroupRateResolver) readRate(ctx context.Context, userID, groupID int64) (cachedUserGroupRate, error) {
	userGroupRateCacheLoadTotal.Add(1)
	if reader, ok := r.repo.(UserGroupRatePricingReader); ok {
		pricing, err := reader.GetPricingRate(ctx, userID, groupID)
		return cachedUserGroupRate{pricing: &pricing, identityConfirmed: err == nil}, err
	}
	if reader, ok := r.repo.(UserGroupRateStrictPercentReader); ok {
		percent, err := reader.GetPercentByUserAndGroupStrict(ctx, userID, groupID)
		rate := cachedUserGroupRate{identityConfirmed: err == nil}
		if percent != nil {
			rate.percent, rate.hasOverride = *percent, true
		}
		return rate, err
	}
	if reader, ok := r.repo.(UserGroupRatePercentReader); ok {
		percent, err := reader.GetPercentByUserAndGroup(ctx, userID, groupID)
		rate := cachedUserGroupRate{}
		if percent != nil {
			rate.percent, rate.hasOverride = *percent, true
		}
		return rate, err
	}
	multiplier, err := r.repo.GetByUserAndGroup(ctx, userID, groupID)
	rate := cachedUserGroupRate{}
	if multiplier != nil {
		rate.legacyMultiplier, rate.hasOverride, rate.usesLegacyMultiplier = *multiplier, true, true
	}
	return rate, err
}

// IsExplicitZero reports whether a user has explicitly configured a zero rate
// for the group. A missing entry is deliberately different from a stored 0.
func (r *userGroupRateResolver) IsExplicitZero(ctx context.Context, userID, groupID int64) bool {
	_, zero := r.ResolveWithExplicitZero(ctx, userID, groupID, 1)
	return zero
}

// Invalidate removes one user/group entry after an administrative update.
func (r *userGroupRateResolver) Invalidate(userID, groupID int64) {
	if r == nil || r.cache == nil || userID <= 0 || groupID <= 0 {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.epoch++
	r.cache.Delete(fmt.Sprintf("%d:%d", userID, groupID))
}

func (r *userGroupRateResolver) InvalidateUser(userID int64) {
	if r == nil || r.cache == nil || userID <= 0 {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.epoch++
	for key := range r.cache.Items() {
		if strings.HasPrefix(key, fmt.Sprintf("%d:", userID)) {
			r.cache.Delete(key)
		}
	}
}

// InvalidateGroup removes all locally cached entries for one group.
func (r *userGroupRateResolver) InvalidateGroup(groupID int64) {
	if r == nil || r.cache == nil || groupID <= 0 {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.epoch++
	suffix := fmt.Sprintf(":%d", groupID)
	for key := range r.cache.Items() {
		if strings.HasSuffix(key, suffix) {
			r.cache.Delete(key)
		}
	}
}

// InvalidateAllUserGroupRateCaches is also used after a subscriber reconnect:
// Pub/Sub messages missed while disconnected must not survive in local caches.
func InvalidateAllUserGroupRateCaches() {
	userGroupRateResolverRegistry.Range(func(key, _ any) bool {
		if resolver, ok := key.(*userGroupRateResolver); ok && resolver.cache != nil {
			resolver.mu.Lock()
			resolver.epoch++
			resolver.cache.Flush()
			resolver.mu.Unlock()
		}
		return true
	})
}

// InvalidateUserGroupRateCaches invalidates one user/group pair in every
// resolver created by the process.
func InvalidateUserGroupRateCaches(userID, groupID int64) {
	userGroupRateResolverRegistry.Range(func(key, _ any) bool {
		if resolver, ok := key.(*userGroupRateResolver); ok {
			resolver.Invalidate(userID, groupID)
		}
		return true
	})
}

// InvalidateUserGroupRateCachesByUser invalidates all group entries for a user
// in every request-path resolver.
func InvalidateUserGroupRateCachesByUser(userID int64) {
	userGroupRateResolverRegistry.Range(func(key, _ any) bool {
		if resolver, ok := key.(*userGroupRateResolver); ok {
			resolver.InvalidateUser(userID)
		}
		return true
	})
}

// InvalidateUserGroupRateCachesByGroup invalidates all user entries for a group
// in every request-path resolver.
func InvalidateUserGroupRateCachesByGroup(groupID int64) {
	userGroupRateResolverRegistry.Range(func(key, _ any) bool {
		if resolver, ok := key.(*userGroupRateResolver); ok {
			resolver.InvalidateGroup(groupID)
		}
		return true
	})
}
