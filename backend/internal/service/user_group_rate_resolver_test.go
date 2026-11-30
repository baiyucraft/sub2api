package service

import (
	"context"
	"fmt"
	"sync/atomic"
	"testing"
	"time"

	gocache "github.com/patrickmn/go-cache"
	"github.com/stretchr/testify/require"
)

type userGroupRateResolverRepoStub struct {
	UserGroupRateRepository

	percent *float64
	err     error
	calls   int
}

type blockedUserGroupRateRepo struct {
	UserGroupRateRepository
	calls   atomic.Int64
	entered chan struct{}
	release chan struct{}
	first   *float64
}

func (s *blockedUserGroupRateRepo) GetPercentByUserID(context.Context, int64) (map[int64]float64, error) {
	panic("unexpected map lookup")
}

func (s *blockedUserGroupRateRepo) GetPercentByUserAndGroup(ctx context.Context, _, _ int64) (*float64, error) {
	if s.calls.Add(1) == 1 {
		close(s.entered)
		select {
		case <-s.release:
			return s.first, nil
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	percent := 50.0
	return &percent, nil
}

func (s *blockedUserGroupRateRepo) GetPercentByUserAndGroupStrict(ctx context.Context, userID, groupID int64) (*float64, error) {
	return s.GetPercentByUserAndGroup(ctx, userID, groupID)
}

func TestUserGroupRateResolverInvalidationPreventsInflightStaleRefill(t *testing.T) {
	for _, mode := range []string{"pair", "user", "group", "reconnect"} {
		for _, missing := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/missing=%t", mode, missing), func(t *testing.T) {
				old := 95.0
				repo := &blockedUserGroupRateRepo{entered: make(chan struct{}), release: make(chan struct{}), first: &old}
				if missing {
					repo.first = nil
				}
				resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				oldResult := make(chan float64, 1)
				go func() { oldResult <- resolver.Resolve(ctx, 101, 202, 1) }()
				select {
				case <-repo.entered:
				case <-ctx.Done():
					t.Fatal("lookup did not reach barrier")
				}
				switch mode {
				case "pair":
					resolver.Invalidate(101, 202)
				case "user":
					resolver.InvalidateUser(101)
				case "group":
					resolver.InvalidateGroup(202)
				case "reconnect":
					InvalidateAllUserGroupRateCaches()
				}
				// This must not join the obsolete singleflight still at the barrier.
				require.Equal(t, 0.5, resolver.Resolve(ctx, 101, 202, 1))
				close(repo.release)
				select {
				case got := <-oldResult:
					require.Equal(t, 0.5, got)
				case <-ctx.Done():
					t.Fatal("in-flight lookup did not finish")
				}
				require.Equal(t, int64(2), repo.calls.Load())
				require.Equal(t, 1.0, resolver.Resolve(ctx, 101, 202, 2))
			})
		}
	}
}

func (s *userGroupRateResolverRepoStub) GetPercentByUserID(context.Context, int64) (map[int64]float64, error) {
	panic("unexpected GetPercentByUserID call")
}

func (s *userGroupRateResolverRepoStub) GetPercentByUserAndGroup(ctx context.Context, userID, groupID int64) (*float64, error) {
	s.calls++
	if s.err != nil {
		return nil, s.err
	}
	return s.percent, nil
}

func (s *userGroupRateResolverRepoStub) GetPercentByUserAndGroupStrict(ctx context.Context, userID, groupID int64) (*float64, error) {
	return s.GetPercentByUserAndGroup(ctx, userID, groupID)
}

func TestUserGroupRateResolverStrictRejectsUnresolvedRate(t *testing.T) {
	repo := &userGroupRateResolverRepoStub{err: context.DeadlineExceeded}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")
	ctx := context.Background()

	_, _, err := resolver.ResolveStrict(ctx, 101, 202, 1.5)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	repo.err = ErrUserGroupRateIdentityMissing
	_, _, err = resolver.ResolveStrict(ctx, 101, 202, 1.5)
	require.ErrorIs(t, err, ErrUserGroupRateIdentityMissing)
	repo.err = nil
	rate, zero, err := resolver.ResolveStrict(ctx, 101, 202, 1.5)
	require.NoError(t, err)
	require.Equal(t, 1.5, rate)
	require.False(t, zero)
	require.Equal(t, 3, repo.calls)
	rate, zero, err = resolver.ResolveStrict(ctx, 101, 202, 2.5)
	require.NoError(t, err)
	require.Equal(t, 2.5, rate)
	require.False(t, zero)
	require.Equal(t, 3, repo.calls)
}

func TestUserGroupRateResolverStrictFirstWaiterCancellation(t *testing.T) {
	explicitZero := 0.0
	repo := &blockedUserGroupRateRepo{
		entered: make(chan struct{}),
		release: make(chan struct{}),
		first:   &explicitZero,
	}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")
	ctx, cancel := context.WithTimeout(context.Background(), userGroupRateLoadTimeout)
	defer cancel()
	first, cancelFirst := context.WithCancel(ctx)
	defer cancelFirst()
	firstErr := make(chan error, 1)
	go func() {
		_, _, err := resolver.ResolveStrict(first, 101, 202, 1.5)
		firstErr <- err
	}()
	select {
	case <-repo.entered:
	case <-ctx.Done():
		t.Fatal("shared lookup did not start")
	}
	cancelFirst()
	select {
	case err := <-firstErr:
		require.ErrorIs(t, err, context.Canceled)
	case <-ctx.Done():
		t.Fatal("canceled waiter still blocked on lookup")
	}
	close(repo.release)
	rate, zero, err := resolver.ResolveStrict(ctx, 101, 202, 1.5)
	require.NoError(t, err)
	require.Zero(t, rate)
	require.True(t, zero)
	require.Equal(t, int64(1), repo.calls.Load())
}

func TestNewUserGroupRateResolver_Defaults(t *testing.T) {
	resolver := newUserGroupRateResolver(nil, nil, 0, nil, "")

	require.NotNil(t, resolver)
	require.NotNil(t, resolver.cache)
	require.Equal(t, defaultUserGroupRateCacheTTL, resolver.cacheTTL)
	require.NotNil(t, resolver.sf)
	require.Equal(t, "service.gateway", resolver.logComponent)
}

func TestUserGroupRateResolverResolve_FallbackForNilResolverAndInvalidIDs(t *testing.T) {
	var nilResolver *userGroupRateResolver
	require.Equal(t, 1.4, nilResolver.Resolve(context.Background(), 101, 202, 1.4))

	resolver := newUserGroupRateResolver(nil, nil, time.Second, nil, "service.test")
	require.Equal(t, 1.4, resolver.Resolve(context.Background(), 0, 202, 1.4))
	require.Equal(t, 1.4, resolver.Resolve(context.Background(), 101, 0, 1.4))
}

func TestUserGroupRateResolverResolve_InvalidCacheEntryLoadsRepoAndCaches(t *testing.T) {
	resetGatewayHotpathStatsForTest()

	percent := 50.0
	repo := &userGroupRateResolverRepoStub{percent: &percent}
	cache := gocache.New(time.Minute, time.Minute)
	cache.Set("101:202", "bad-cache", time.Minute)
	resolver := newUserGroupRateResolver(repo, cache, time.Minute, nil, "service.test")

	got := resolver.Resolve(context.Background(), 101, 202, 1.2)
	require.Equal(t, 0.6, got)
	require.Equal(t, 1, repo.calls)

	cached, ok := cache.Get("101:202")
	require.True(t, ok)
	entry, ok := cached.(cachedUserGroupRate)
	require.True(t, ok)
	require.Equal(t, percent, entry.percent)
	require.True(t, entry.hasOverride)

	hit, miss, load, _, fallback := GatewayUserGroupRateCacheStats()
	require.Equal(t, int64(0), hit)
	require.Equal(t, int64(1), miss)
	require.Equal(t, int64(1), load)
	require.Equal(t, int64(0), fallback)
}

func TestGatewayServiceGetUserGroupRateMultiplier_FallbacksAndUsesExistingResolver(t *testing.T) {
	var nilSvc *GatewayService
	require.Equal(t, 1.3, nilSvc.getUserGroupRateMultiplier(context.Background(), 101, 202, 1.3))

	percent := 150.0
	repo := &userGroupRateResolverRepoStub{percent: &percent}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.gateway")
	svc := &GatewayService{userGroupRateResolver: resolver}

	got := svc.getUserGroupRateMultiplier(context.Background(), 101, 202, 1.2)
	require.Equal(t, 1.8, got)
	require.Equal(t, 1, repo.calls)
}

func TestUserGroupRateResolver_ExplicitZeroAndInvalidation(t *testing.T) {
	percent := 62.5
	repo := &userGroupRateResolverRepoStub{percent: &percent}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")

	require.False(t, resolver.IsExplicitZero(context.Background(), 101, 202))
	percent = 0
	// The cached positive value must remain until the administrative invalidation.
	require.False(t, resolver.IsExplicitZero(context.Background(), 101, 202))
	InvalidateUserGroupRateCaches(101, 202)
	require.True(t, resolver.IsExplicitZero(context.Background(), 101, 202))

	percent = 75
	InvalidateUserGroupRateCaches(101, 202)
	require.Equal(t, 1.5, resolver.Resolve(context.Background(), 101, 202, 2.0))
}

func TestUserGroupRateResolver_MissingRateFallsBackToGroupDefault(t *testing.T) {
	repo := &userGroupRateResolverRepoStub{percent: nil}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")

	require.False(t, resolver.IsExplicitZero(context.Background(), 101, 202))
	require.Equal(t, 2.0, resolver.Resolve(context.Background(), 101, 202, 2.0))
}

func TestUserGroupRateResolver_CachedPercentTracksCurrentGroupRate(t *testing.T) {
	percent := 50.0
	repo := &userGroupRateResolverRepoStub{percent: &percent}
	resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")

	require.Equal(t, 0.5, resolver.Resolve(context.Background(), 101, 202, 1.0))
	require.Equal(t, 1.0, resolver.Resolve(context.Background(), 101, 202, 2.0))
	require.Equal(t, 1, repo.calls)
}

func TestUserGroupRateInheritedDefaultPreservesMediaAndSubscriptionComposition(t *testing.T) {
	for _, groupType := range []string{SubscriptionTypeStandard, SubscriptionTypeSubscription} {
		for _, percent := range []float64{95, 0} {
			t.Run(fmt.Sprintf("%s/%g", groupType, percent), func(t *testing.T) {
				repo := &userGroupRateResolverRepoStub{percent: &percent}
				resolver := newUserGroupRateResolver(repo, nil, time.Minute, nil, "service.test")
				group := newPeakGroup(true, "14:00", "18:00", 3)
				group.SubscriptionType = groupType
				group.RateMultiplier = .2
				group.ImageRateIndependent = true
				group.ImageRateMultiplier = .5
				group.VideoRateIndependent = true
				group.VideoRateMultiplier = .7
				base, explicitZero := resolver.ResolveWithExplicitZero(context.Background(), 135, 8, group.RateMultiplier)
				text, image := computePeakAwareMultipliersForUser(&APIKey{Group: group}, base, at(15, 30), explicitZero)
				video := resolveVideoRateMultiplierForUser(&APIKey{Group: group}, base, explicitZero)
				if percent == 0 {
					require.True(t, explicitZero)
					require.Zero(t, text)
					require.Zero(t, image)
					require.Zero(t, video)
				} else {
					require.False(t, explicitZero)
					require.Equal(t, .5, image)
					require.Equal(t, .7, video)
					peak := 1.0
					if groupType == SubscriptionTypeSubscription {
						peak = 3
					}
					require.InDelta(t, .19*peak, text, 1e-12)
				}
			})
		}
	}
}
