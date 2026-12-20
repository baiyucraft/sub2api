package repository

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func adaptiveTestExtra(start int) map[string]any {
	return map[string]any{"adaptive_concurrency": map[string]any{"enabled": true, "start": start}}
}

func TestAdaptiveConcurrencyProviderChangeUnderOverride(t *testing.T) {
	snapshot := func(limit int) map[string]any {
		extra := adaptiveTestExtra(0)
		extra[service.UpstreamSchedulerConcurrencyOverrideKey] = 30
		extra["upstream_concurrency_snapshot"] = map[string]any{
			"status": "current", "semantics": "limited", "limit": strconv.Itoa(limit),
		}
		return extra
	}
	before, after := snapshot(20), snapshot(5)
	require.True(t, upstreamConcurrencyChanged(before, after))
	require.True(t, upstreamConcurrencyChanged(after, before))
	require.False(t, upstreamConcurrencyChanged(snapshot(35), snapshot(40)), "both capped at 30")
	require.False(t, upstreamConcurrencyChanged(snapshot(5), after))
	cfg := &service.UpstreamConfig{ID: 42, Extra: before, UpdatedAt: time.Now()}
	old := service.UpstreamConcurrencyAccount(cfg)
	cfg.UpdatedAt = cfg.UpdatedAt.Add(time.Second)
	cfg.Extra = after
	current := service.UpstreamConcurrencyAccount(cfg)
	oldMetadata := buildSchedulerMetadataAccount(*old)
	currentMetadata := buildSchedulerMetadataAccount(*current)
	require.Equal(t, 30, currentMetadata.SchedulingConcurrencyTarget().Limit)
	require.Equal(t, 20, oldMetadata.SchedulingConcurrencyTarget().Adaptive.Ceiling)
	require.Equal(t, 5, currentMetadata.SchedulingConcurrencyTarget().Adaptive.Ceiling)

	server := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = client.Close() })
	svc := service.NewConcurrencyService(NewConcurrencyCache(client, 15, 60))
	ctx := service.WithAdaptiveConcurrency(context.Background(), true)
	for i := range 5 {
		result, err := svc.AcquireTargetSlot(ctx, oldMetadata.SchedulingConcurrencyTarget())
		require.NoError(t, err)
		require.True(t, result.Acquired, "slot %d", i)
		defer result.ReleaseFunc()
	}
	require.Equal(t, 5, svc.AdaptiveConcurrencyBatch(ctx, []*service.Account{current})[cfg.ID])
	for _, account := range []*service.Account{&currentMetadata, &oldMetadata} {
		result, err := svc.AcquireTargetSlot(ctx, account.SchedulingConcurrencyTarget())
		require.NoError(t, err)
		require.False(t, result.Acquired, "stale retry must not reopen the pool")
	}
	require.Equal(t, 5, svc.AdaptiveConcurrencyBatch(ctx, []*service.Account{old})[cfg.ID])
}

func TestAdaptiveConcurrencySchedulerMetadata(t *testing.T) {
	extra := adaptiveTestExtra(3)
	extra["private"] = "must-not-copy"
	oauth := &service.Account{ID: 1, Type: service.AccountTypeOAuth, Extra: extra, Concurrency: 8, UpdatedAt: time.Now()}
	parent := service.UpstreamConcurrencyAccount(&service.UpstreamConfig{ID: 2, Extra: extra, UpdatedAt: time.Now()})
	parent.Extra = adaptiveTestExtra(1)
	for _, account := range []*service.Account{oauth, parent} {
		raw, err := json.Marshal(buildSchedulerMetadataAccount(*account))
		require.NoError(t, err)
		require.NotContains(t, string(raw), "must-not-copy")
		var projected service.Account
		require.NoError(t, json.Unmarshal(raw, &projected))
		require.Equal(t, account.SchedulingConcurrencyTarget(), projected.SchedulingConcurrencyTarget())
		require.Equal(t, service.AccountSchedulingLoadDescriptor(account), service.AccountSchedulingLoadDescriptor(&projected))
	}
}

func TestAdaptiveConcurrencyCooldown(t *testing.T) {
	server := miniredis.RunT(t)
	now := time.Now().UTC()
	server.SetTime(now)
	client := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = client.Close() })
	svc := service.NewConcurrencyService(NewConcurrencyCache(client, 15, 60))
	ctx := service.WithAdaptiveConcurrency(context.Background(), true)
	a := &service.Account{ID: 1, Type: service.AccountTypeOAuth, Concurrency: 7, Extra: adaptiveTestExtra(0)}
	effective := func() int { return svc.AdaptiveConcurrencyBatch(ctx, []*service.Account{a})[1] }
	// A late completion from the old generation must not trigger a second
	// decrease, even if the stream outlasts the entire cooldown.
	old := service.WithAdaptiveConcurrency(context.Background(), true)
	lease, err := svc.AcquireTargetSlot(old, a.SchedulingConcurrencyTarget())
	require.NoError(t, err)
	require.True(t, lease.Acquired)
	defer lease.ReleaseFunc()
	event := svc.ObserveAdaptiveConcurrency(ctx, a, false, true)
	require.Equal(t, &service.AdaptiveState{Reason: "concurrency_decreased", PreviousConcurrency: 7, EffectiveConcurrency: 5, RetryAfterSeconds: 60}, event)
	require.Equal(t, 5, effective())
	server.SetTime(now.Add(time.Minute - time.Millisecond))
	require.Nil(t, svc.ObserveAdaptiveConcurrency(ctx, a, false, true))
	require.Equal(t, 5, effective())
	server.SetTime(now.Add(time.Minute))
	svc.ObserveAdaptiveConcurrency(old, a, false, true)
	require.Equal(t, 5, effective())
	for i, want := range []int{4, 3, 2, 1, 1} {
		server.SetTime(now.Add(time.Duration(i+1) * time.Minute))
		svc.ObserveAdaptiveConcurrency(ctx, a, false, true)
		require.Equal(t, want, effective())
	}
}

func TestAdaptiveConcurrencyRedis(t *testing.T) {
	server := miniredis.RunT(t)
	testAdaptiveConcurrencyInstances(t, server.Addr())
}

func TestAdaptiveConcurrencyRealRedis(t *testing.T) {
	addr := os.Getenv("SUB2API_TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("set SUB2API_TEST_REDIS_ADDR to a local test Redis")
	}
	host, _, err := net.SplitHostPort(addr)
	require.NoError(t, err)
	require.True(t, host == "localhost" || net.ParseIP(host).IsLoopback(), "local Redis only")
	testAdaptiveConcurrencyInstances(t, addr)
}

// DB 6 is isolated from other local test suites. A random high target ID
// scopes all data and active-index members. Clean up only those exact keys.
func testAdaptiveConcurrencyInstances(t *testing.T, addr string) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	ctx = service.WithAdaptiveConcurrency(ctx, true)
	var random [8]byte
	_, err := rand.Read(random[:])
	require.NoError(t, err)
	id := int64(binary.BigEndian.Uint64(random[:])>>12) + 1<<52
	user, api := id+3, id+4
	clients := make([]*redis.Client, 2)
	caches := make([]*concurrencyCache, 2)
	services := make([]*service.ConcurrencyService, 2)
	for i := range services {
		client := redis.NewClient(&redis.Options{Addr: addr, DB: 6, MaxRetries: -1})
		t.Cleanup(func() { _ = client.Close() })
		require.NoError(t, client.Ping(ctx).Err())
		clients[i] = client
		caches[i] = NewConcurrencyCache(client, 15, 90).(*concurrencyCache)
		services[i] = service.NewConcurrencyService(caches[i])
	}
	client := clients[0]
	cfg := &service.UpstreamConfig{ID: id, Extra: adaptiveTestExtra(7), UpdatedAt: time.Now()}
	cfg.Extra[service.UpstreamSchedulerConcurrencyOverrideKey] = 20
	cfg.Extra["upstream_concurrency_snapshot"] = map[string]any{"status": "current", "semantics": "limited", "limit": "8"}
	first := service.UpstreamConcurrencyAccount(cfg)
	first.ID = id + 1
	second := service.UpstreamConcurrencyAccount(cfg)
	second.ID = id + 2
	accounts := []*service.Account{first, second}
	target := first.SchedulingConcurrencyTarget()
	key := adaptiveConcurrencyKey(target)
	loadFactor := 40
	oauth := &service.Account{ID: id, Concurrency: 10, Type: service.AccountTypeOAuth, Extra: adaptiveTestExtra(2), LoadFactor: &loadFactor, UpdatedAt: cfg.UpdatedAt}
	local := oauth.SchedulingConcurrencyTarget()
	localKey := adaptiveConcurrencyKey(local)
	t.Cleanup(func() {
		cleanup, stop := context.WithTimeout(context.Background(), 4*time.Second)
		defer stop()
		for _, target := range []service.ConcurrencyTarget{target, local} {
			slot, live, wait, index, _ := targetKeys(target)
			require.NoError(t, client.Del(cleanup, slot, live, wait, adaptiveConcurrencyKey(target)).Err())
			require.NoError(t, client.ZRem(cleanup, index, strconv.FormatInt(id, 10)).Err())
		}
		require.NoError(t, client.Del(cleanup, liveUserSlotKey(user), liveAPIKeySlotKey(api)).Err())
	})
	expectLimit := func(want int) {
		t.Helper()
		for _, svc := range services {
			require.Equal(t, map[int64]int{first.ID: want, second.ID: want}, svc.AdaptiveConcurrencyBatch(ctx, accounts))
		}
	}
	expectLimit(7)
	require.Zero(t, client.Exists(ctx, key).Val(), "diagnostics are read-only")
	const workers = 32
	race := func(run func(int)) {
		start := make(chan struct{})
		var wg sync.WaitGroup
		for i := range workers {
			wg.Go(func() {
				<-start
				run(i)
			})
		}
		close(start)
		wg.Wait()
	}
	var results [workers]*service.AcquireResult
	var errs [workers]error
	race(func(i int) {
		results[i], errs[i] = services[i%2].AcquireTargetSlot(ctx, accounts[i%2].SchedulingConcurrencyTarget())
	})
	var releases []func()
	for i, r := range results {
		require.NoError(t, errs[i])
		if r.Acquired {
			releases = append(releases, r.ReleaseFunc)
		}
	}
	require.Len(t, releases, 7, "one shared pool across both clients and account IDs")
	descriptors := []service.AccountWithConcurrency{service.AccountSchedulingLoadDescriptor(first), service.AccountSchedulingLoadDescriptor(second)}
	checkLoad := func(want int) {
		t.Helper()
		loads, err := services[0].GetAccountsLoadBatch(ctx, descriptors)
		require.NoError(t, err)
		for _, a := range accounts {
			require.Equal(t, want, loads[a.ID].LoadRate)
		}
	}
	checkLoad(100)
	// Convert an already held ordinary slot to a Live lease at capacity.
	ok, err := caches[0].AcquireLiveTargetLease(ctx, target, user, 20, api, "live", true)
	require.NoError(t, err)
	require.True(t, ok)
	releases[0]()
	checkLoad(100)
	race(func(i int) { services[i%2].ObserveAdaptiveConcurrency(ctx, accounts[i%2], false, false) })
	expectLimit(7)
	race(func(i int) { services[i%2].ObserveAdaptiveConcurrency(ctx, accounts[i%2], false, true) })
	expectLimit(5)
	checkLoad(140)
	next, err := client.HGet(ctx, key, "next_ms").Int64()
	require.NoError(t, err)
	now, err := client.Time(ctx).Result()
	require.NoError(t, err)
	require.InDelta(t, 60000, next-now.UnixMilli(), 5000)
	race(func(i int) { services[i%2].ObserveAdaptiveConcurrency(ctx, accounts[i%2], true, false) })
	expectLimit(5)
	ok, err = caches[1].RefreshLiveTargetLease(ctx, target, user, api, "live")
	require.NoError(t, err)
	require.True(t, ok)
	ok, err = caches[1].AcquireLiveTargetLease(ctx, target, user, 20, api, "new", true)
	require.NoError(t, err)
	require.False(t, ok)
	require.NoError(t, caches[1].ReleaseLiveTargetLease(ctx, target, user, api, "live"))
	ok, err = services[0].IncrementTargetWaitCount(ctx, target, 4)
	require.NoError(t, err)
	require.True(t, ok)
	// The wait plan captured the original target. Retries must use the new limit.
	checkLoad(140) // 6 ordinary slots plus one waiter, effective limit 5.
	for i := 1; i <= 2; i++ {
		releases[i]()
		result, err := services[1].AcquireTargetSlot(ctx, target)
		require.NoError(t, err)
		require.Equal(t, i == 2, result.Acquired)
		if result.Acquired {
			result.ReleaseFunc()
		}
	}
	services[1].DecrementTargetWaitCount(ctx, target)
	for _, release := range releases[3:] {
		release()
	}
	checkLoad(0)
	off := service.WithAdaptiveConcurrency(ctx, false)
	require.Equal(t, 20, services[0].AdaptiveConcurrencyBatch(off, accounts)[first.ID])
	services[0].ObserveAdaptiveConcurrency(off, first, false, true)
	expectLimit(5)

	// Same numeric ID, distinct account target. No growth without demand.
	standalone := []*service.Account{oauth}
	assertLocal := func(want int) {
		t.Helper()
		require.Equal(t, want, services[1].AdaptiveConcurrencyBatch(ctx, standalone)[id])
	}
	observeSuccesses := func(n int) {
		for i := range n {
			services[i%2].ObserveAdaptiveConcurrency(ctx, oauth, true, false)
		}
	}
	observeSuccesses(25)
	assertLocal(2)
	services[1].ObserveAdaptiveConcurrency(ctx, oauth, false, false)
	ok, err = services[0].IncrementTargetWaitCount(ctx, local, 5)
	require.NoError(t, err)
	require.True(t, ok)
	observeSuccesses(19)
	assertLocal(2)
	load, err := services[0].GetAccountsLoadBatch(ctx, []service.AccountWithConcurrency{service.AccountSchedulingLoadDescriptor(oauth)})
	require.NoError(t, err)
	require.Equal(t, 50, load[id].LoadRate)
	require.Equal(t, 2, load[id].AdaptiveLimit)
	load, err = services[0].GetAccountsLoadBatch(off, []service.AccountWithConcurrency{service.AccountSchedulingLoadDescriptor(oauth)})
	require.NoError(t, err)
	require.Zero(t, load[id].AdaptiveLimit)
	require.Equal(t, 2, load[id].LoadRate, "disabled restores the virtual load factor")
	race(func(i int) { services[i%2].ObserveAdaptiveConcurrency(ctx, oauth, true, false) })
	assertLocal(3)
	services[1].DecrementTargetWaitCount(ctx, local)
	expectLimit(5)
	require.Positive(t, client.TTL(ctx, localKey).Val())
	// A newer unrelated row write must preserve the limit and cooldown.
	updated := *oauth
	updated.UpdatedAt = oauth.UpdatedAt.Add(time.Second)
	services[1].ObserveAdaptiveConcurrency(ctx, &updated, false, true)
	assertLocal(3)
	// A new policy resets to its own start. Old observations and retries
	// from the other instance must not reinstall the previous generation.
	updated.Extra = adaptiveTestExtra(1)
	updated.UpdatedAt = updated.UpdatedAt.Add(time.Second)
	active, err := services[1].AcquireTargetSlot(ctx, updated.SchedulingConcurrencyTarget())
	require.NoError(t, err)
	require.True(t, active.Acquired)
	services[0].ObserveAdaptiveConcurrency(ctx, oauth, false, true)
	assertLocal(1)
	ok, err = caches[0].AcquireConcurrencyTargetSlot(ctx, local, "stale-retry")
	require.NoError(t, err)
	require.False(t, ok)
	require.Equal(t, "1", client.HGet(ctx, localKey, "start").Val())
	ok, err = caches[0].AcquireConcurrencyTargetSlot(off, local, "disabled")
	require.NoError(t, err)
	require.True(t, ok)
	require.NoError(t, caches[0].ReleaseConcurrencyTargetSlot(off, local, "disabled"))
	active.ReleaseFunc()
	// Race ordinary and Live admission against the same one-slot limit.
	var won [workers]bool
	race(func(i int) {
		request := fmt.Sprintf("mixed-%d", i)
		target := updated.SchedulingConcurrencyTarget()
		if i%2 == 0 {
			won[i], errs[i] = caches[0].AcquireConcurrencyTargetSlot(ctx, target, request)
		} else {
			won[i], errs[i] = caches[1].AcquireLiveTargetLease(ctx, target, user, 20, api, request, false)
		}
	})
	winners := 0
	for i, ok := range won {
		require.NoError(t, errs[i])
		if ok {
			winners++
		}
	}
	require.Equal(t, 1, winners)
}
