package service

import (
	"context"
	"crypto/rand"
	"net"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

type adaptiveFixture struct {
	*AdaptiveHealth
	t      *testing.T
	ctx    context.Context
	server *miniredis.Miniredis
	clock  time.Time
	cfg    AdaptiveSchedulingSettings
}

func newAdaptiveFixture(t *testing.T) *adaptiveFixture {
	srv := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: srv.Addr(), MaxRetries: -1})
	t.Cleanup(func() { _ = client.Close() })
	now := time.Unix(1800000000, 0).UTC() // aligned to a 30-second bucket
	srv.SetTime(now)
	return &adaptiveFixture{
		AdaptiveHealth: NewAdaptiveHealth(client), t: t, server: srv, clock: now,
		ctx: context.Background(), cfg: DefaultAdaptiveSchedulingSettings(),
	}
}

func (f *adaptiveFixture) advance(seconds int) {
	d := time.Duration(seconds) * time.Second
	f.clock = f.clock.Add(d)
	f.server.FastForward(d)
	f.server.SetTime(f.clock)
}

func (f *adaptiveFixture) read(id AdaptiveID) AdaptiveState {
	f.t.Helper()
	rows := f.Read(f.ctx, []AdaptiveID{id})
	require.Contains(f.t, rows, id.AccountID)
	return rows[id.AccountID]
}

func (f *adaptiveFixture) record(id AdaptiveID, outcome string, n int) *AdaptiveState {
	f.t.Helper()
	var event *AdaptiveState
	for range n {
		event = f.Observe(f.ctx, id, "", outcome, f.cfg)
	}
	return event
}

func TestAdaptiveRecentOverloadCountdown(t *testing.T) {
	f := newAdaptiveFixture(t)
	id := AdaptiveID{AccountID: 7, Platform: "gemini"}
	require.Equal(t, 60, f.record(id, "overload", 1).RetryAfterSeconds)
	f.advance(59)
	require.Equal(t, 1, f.read(id).RetryAfterSeconds)
	f.advance(1)
	require.Zero(t, f.read(id).RetryAfterSeconds)
}

func TestAdaptiveHealthRouteAttribution(t *testing.T) {
	a := AdaptiveID{AccountID: 1, Platform: "openai", Route: "private-route", Key: "private-key"}
	b := AdaptiveID{AccountID: 2, Platform: a.Platform, Route: a.Route, Key: "second-key"}
	f := newAdaptiveFixture(t)
	require.Empty(t, f.Claim(f.ctx, a))
	f.record(a, "failure", 2)
	same := b
	same.Key = a.Key
	f.record(same, "failure", 1)
	require.Equal(t, "healthy", f.read(b).RouteState)
	missing := b
	missing.Key = ""
	f.record(missing, "failure", 1)
	require.Equal(t, "healthy", f.read(b).RouteState)
	event := f.record(b, "overload", 1)
	require.NotNil(t, event)
	require.Equal(t, "recent_overload", event.Reason)
	require.Equal(t, "healthy", event.RouteState, "different failure classes")
	event = f.record(b, "failure", 1)
	require.NotNil(t, event)
	require.Equal(t, "route_open", event.Reason)
	require.Equal(t, 6, event.Failures)
	require.Equal(t, 15, event.RetryAfterSeconds)
	require.True(t, event.RecentOverload)
	require.False(t, f.read(a).RecentOverload)
	require.Empty(t, f.Claim(f.ctx, a))
	require.Nil(t, f.record(a, "success", 1))
	require.Equal(t, "open", f.read(a).RouteState)
	require.Equal(t, "recent_overload", f.record(a, "overload", 1).Reason)
	require.Equal(t, 6, f.read(a).Samples)
	other := b
	other.Route = "unrelated"
	require.Equal(t, "healthy", f.read(other).RouteState)
	other.Route = ""
	require.Equal(t, 3, f.read(other).Samples, "shared failure is not an account failure too")
	other.Platform = "different"
	other.Route = a.Route
	require.Equal(t, AdaptiveState{RouteState: "healthy", AccountState: "healthy"}, f.read(other))
	for _, k := range f.server.Keys() {
		require.NotContains(t, k, a.Route)
		if f.server.Type(k) == "hash" {
			fields, err := f.server.HKeys(k)
			require.NoError(t, err)
			for _, field := range fields {
				require.NotContains(t, f.server.HGet(k, field), a.Key)
			}
		}
	}
}

func TestAdaptiveHealthRouteWindows(t *testing.T) {
	a := AdaptiveID{AccountID: 11, Platform: "p", Route: "r", Key: "one"}
	b := AdaptiveID{AccountID: 12, Platform: "p", Route: "r", Key: "two"}
	t.Run("ratio and success breaks streak", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		for _, id := range []AdaptiveID{a, b} {
			f.record(id, "failure", 1)
			f.record(id, "success", 1)
		}
		f.record(b, "success", 1)
		require.Equal(t, "healthy", f.read(a).RouteState)
		event := f.record(b, "failure", 1)
		require.NotNil(t, event)
		require.Equal(t, "route_open", event.Reason)
		require.Equal(t, 6, event.Samples)
		require.Equal(t, 3, event.Failures)
	})
	t.Run("sixth sample can be a success", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		for _, id := range []AdaptiveID{a, b, a} {
			f.record(id, "failure", 1)
			f.record(id, "success", 1)
		}
		state := f.read(b)
		require.Equal(t, "open", state.RouteState)
		require.Equal(t, 6, state.Samples)
		require.Equal(t, 3, state.Failures)
	})
	t.Run("overload needs two recent keys", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(a, "overload", 3)
		require.Equal(t, "healthy", f.read(a).RouteState)
		f.advance(59)
		require.True(t, f.read(a).RecentOverload)
		f.record(b, "overload", 1)
		require.Equal(t, "open", f.read(b).RouteState)
		f.advance(1)
		require.False(t, f.read(a).RecentOverload)
		require.True(t, f.read(b).RecentOverload)
	})
	t.Run("old evidence expires and success resets streak", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(a, "failure", 2)
		f.advance(60)
		f.record(b, "failure", 3)
		require.Equal(t, "healthy", f.read(b).RouteState)
		f.record(a, "success", 1)
		f.record(a, "failure", 1)
		require.Equal(t, "healthy", f.read(a).RouteState)
		f.record(a, "failure", 1)
		require.Equal(t, "open", f.read(a).RouteState)
	})
	t.Run("explicit capacity first meets threshold then affects only route", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(a, "shared_overload", 2)
		require.Equal(t, "healthy", f.read(a).RouteState)
		f.record(a, "shared_overload", 1)
		require.Equal(t, "open", f.read(b).RouteState)
		a.Route = ""
		state := f.read(a)
		require.True(t, state.RecentOverload)
		require.Zero(t, state.Samples)
		require.Equal(t, "healthy", state.RouteState)
	})
}

func TestAdaptiveHealthAccountThresholds(t *testing.T) {
	id := AdaptiveID{AccountID: 1, Platform: "p"}
	t.Run("strictly over 95 percent", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(id, "success", 1)
		f.record(id, "failure", 19)
		f.record(id, "cancel", 1)
		require.Equal(t, AdaptiveState{RouteState: "healthy", AccountState: "healthy", Samples: 20, Failures: 19}, f.read(id))
		event := f.record(id, "failure", 1)
		require.NotNil(t, event)
		require.Equal(t, "account_open", event.Reason)
		require.Equal(t, 60, event.RetryAfterSeconds)
		require.Equal(t, 20, event.Failures)
		require.Equal(t, 21, event.Samples)
	})
	t.Run("minimum and rolling expiry", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(id, "failure", 7)
		f.advance(299)
		f.record(id, "failure", 12)
		require.Equal(t, 19, f.read(id).Samples)
		f.advance(1)
		require.Equal(t, 12, f.read(id).Samples)
		f.record(id, "failure", 7)
		require.Equal(t, "healthy", f.read(id).AccountState)
		f.record(id, "failure", 1)
		require.Equal(t, "open", f.read(id).AccountState)
	})
	t.Run("two 30 second buckets", func(t *testing.T) {
		f := newAdaptiveFixture(t)
		f.record(id, "success", 20)
		f.advance(30)
		f.record(id, "failure", 50)
		require.Equal(t, "healthy", f.read(id).AccountState)
		f.advance(30)
		f.record(id, "failure", 49)
		require.Equal(t, "healthy", f.read(id).AccountState)
		event := f.record(id, "failure", 1)
		require.NotNil(t, event)
		require.Equal(t, 100, event.Samples)
		require.Equal(t, 100, event.Failures)
		require.Equal(t, "open", event.AccountState)
	})
}

func TestAdaptiveHealthPlatformGuard(t *testing.T) {
	f := newAdaptiveFixture(t)
	ids := []AdaptiveID{{AccountID: 1, Platform: "p"}, {AccountID: 2, Platform: "p"}, {AccountID: 3, Platform: "p"}}
	f.record(AdaptiveID{AccountID: 4, Platform: "q"}, "success", 1)
	for _, id := range ids {
		f.record(id, "failure", 19)
	}
	for i, id := range ids {
		event := f.record(id, "failure", 1)
		if i == 0 {
			require.NotNil(t, event)
			require.Equal(t, "platform_all_unhealthy", event.Reason)
		} else {
			require.Nil(t, event, "deduplicate the platform warning")
		}
		require.Equal(t, "healthy", f.read(id).AccountState)
	}
	f.record(AdaptiveID{AccountID: 4, Platform: "p"}, "success", 1)
	require.Equal(t, "account_open", f.record(ids[0], "failure", 1).Reason)
}

func TestAdaptiveHealthLeaseGeneration(t *testing.T) {
	f := newAdaptiveFixture(t)
	id := AdaptiveID{AccountID: 1, Platform: "p", Route: "r", Key: "one"}
	f.record(id, "shared_overload", 3)
	f.advance(15)
	require.Equal(t, "half_open", f.read(id).RouteState)
	t1 := f.Claim(f.ctx, id)
	require.NotEmpty(t, t1)
	require.True(t, f.read(id).Probe)
	wrong := id
	wrong.Key = "two"
	require.Nil(t, f.Observe(f.ctx, wrong, t1, "success", f.cfg))
	require.Empty(t, f.Claim(f.ctx, id))
	ctx, cancel := context.WithCancel(f.ctx)
	cancel()
	require.Nil(t, f.Observe(ctx, id, t1, "cancel", f.cfg))
	require.False(t, f.read(id).Probe)
	require.Equal(t, 3, f.read(id).Samples)
	t2 := f.Claim(f.ctx, id)
	require.NotEmpty(t, t2)
	require.NotEqual(t, t1, t2)
	require.Nil(t, f.Observe(f.ctx, id, t1, "cancel", f.cfg))
	require.Empty(t, f.Claim(f.ctx, id))
	f.advance(30)
	require.Nil(t, f.Observe(f.ctx, id, t2, "failure", f.cfg))
	t3 := f.Claim(f.ctx, id)
	require.NotEmpty(t, t3)
	require.Nil(t, f.Observe(f.ctx, id, t2, "success", f.cfg))
	require.Nil(t, f.record(id, "success", 1))
	require.True(t, f.read(id).Probe)
	event := f.Observe(f.ctx, id, t3, "success", f.cfg)
	require.NotNil(t, event)
	require.Equal(t, "route_recovered", event.Reason)
	require.Equal(t, "healthy", event.RouteState)
	require.False(t, event.Probe)
	require.True(t, event.RecentOverload)
	require.Zero(t, event.Samples)
	require.Nil(t, f.Observe(f.ctx, id, t3, "failure", f.cfg))
	require.Empty(t, f.Claim(f.ctx, id))
}

func TestAdaptiveHealthRenew(t *testing.T) {
	f := newAdaptiveFixture(t)
	id := AdaptiveID{AccountID: 1, Platform: "p", Route: "r", Key: "one"}
	f.record(id, "shared_overload", 3)
	f.advance(15)
	token := f.Claim(f.ctx, id)
	require.NotEmpty(t, token)
	f.advance(20)
	for _, wrong := range []AdaptiveID{
		{AccountID: 2, Platform: "p", Route: "r", Key: "one"},
		{AccountID: 1, Platform: "p", Route: "r", Key: "two"},
		{AccountID: 1, Platform: "p", Route: "s", Key: "one"},
		{AccountID: 1, Platform: "q", Route: "r", Key: "one"},
	} {
		require.False(t, f.Renew(f.ctx, wrong, token))
	}
	require.False(t, f.Renew(f.ctx, id, ""))
	require.False(t, f.Renew(f.ctx, id, "stale"))
	require.Equal(t, 10, f.read(id).RetryAfterSeconds)
	require.True(t, f.Renew(f.ctx, id, token))
	require.Equal(t, 30, f.read(id).RetryAfterSeconds)
	f.advance(11)
	require.Empty(t, f.Claim(f.ctx, id), "renewal outlives the original deadline")
	f.advance(19)
	require.False(t, f.Renew(f.ctx, id, token), "expiry is final even before another claim")
	next := f.Claim(f.ctx, id)
	require.NotEmpty(t, next)
	f.advance(10)
	require.False(t, f.Renew(f.ctx, id, token))
	require.Equal(t, 20, f.read(id).RetryAfterSeconds)
	f.Observe(f.ctx, id, next, "cancel", f.cfg)
	require.False(t, f.Renew(f.ctx, id, next))
	require.False(t, f.read(id).Probe)
}

func TestAdaptiveHealthBackoff(t *testing.T) {
	for _, test := range []struct {
		name, route, outcome string
		samples              int
		delays               []int
	}{
		{"account", "", "failure", 20, []int{60, 120, 240, 480, 900, 900}},
		{"route", "r", "shared_overload", 3, []int{15, 30, 60, 120, 240, 300, 300}},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := newAdaptiveFixture(t)
			id := AdaptiveID{AccountID: 1, Platform: "p", Route: test.route}
			event := f.record(id, test.outcome, test.samples)
			for i, delay := range test.delays {
				require.NotNil(t, event)
				require.Equal(t, delay, event.RetryAfterSeconds)
				f.advance(delay - 1)
				require.Empty(t, f.Claim(f.ctx, id))
				f.advance(1)
				token := f.Claim(f.ctx, id)
				require.NotEmpty(t, token)
				outcome := "failure"
				if i == len(test.delays)-1 {
					outcome = "success"
				}
				event = f.Observe(f.ctx, id, token, outcome, f.cfg)
			}
			require.NotNil(t, event)
			require.Equal(t, test.name+"_recovered", event.Reason)
			require.Equal(t, AdaptiveState{RouteState: "healthy", AccountState: "healthy"}, f.read(id))
		})
	}
}

func TestAdaptiveHealthBothDomains(t *testing.T) {
	f := newAdaptiveFixture(t)
	a := AdaptiveID{AccountID: 1, Platform: "p", Route: "r", Key: "one"}
	b := AdaptiveID{AccountID: 2, Platform: "p", Route: "r", Key: "two"}
	account := a
	account.Route = ""
	f.record(account, "failure", 20)
	f.record(b, "shared_overload", 3)
	f.advance(15)
	require.Empty(t, f.Claim(f.ctx, a), "account still cooling down")
	f.advance(45)
	token := f.Claim(f.ctx, a)
	require.NotEmpty(t, token)
	require.Empty(t, f.Claim(f.ctx, b))
	require.Empty(t, f.Claim(f.ctx, account))
	f.advance(20)
	require.False(t, f.Renew(f.ctx, account, token))
	require.True(t, f.Renew(f.ctx, a, token))
	f.advance(11)
	require.True(t, f.read(b).Probe, "route lease renewed")
	require.True(t, f.read(account).Probe, "account lease renewed")
	require.Nil(t, f.Observe(f.ctx, b, token, "cancel", f.cfg))
	require.True(t, f.read(a).Probe)
	// A route probe failure leaves the account at the previous generation's
	// cooldown. There is no second penalty for the same shared incident.
	event := f.Observe(f.ctx, a, token, "failure", f.cfg)
	require.NotNil(t, event)
	require.Equal(t, "route_reopen", event.Reason)
	require.Equal(t, "open", event.RouteState)
	require.Equal(t, "half_open", event.AccountState)
	require.Equal(t, 30, event.RetryAfterSeconds)
	f.advance(30)
	next := f.Claim(f.ctx, a)
	require.NotEmpty(t, next)
	f.Observe(f.ctx, a, next, "success", f.cfg)
	require.Equal(t, AdaptiveState{RouteState: "healthy", AccountState: "healthy"}, f.read(a))
}

func TestAdaptiveHealthSettingsBatchAndFailure(t *testing.T) {
	f := newAdaptiveFixture(t)
	id := AdaptiveID{AccountID: 1, Platform: "p", Route: "r"}
	f.cfg.Enabled = false
	f.record(id, "overload", 1)
	f.cfg.Enabled = true
	f.cfg.RouteHealth, f.cfg.AccountBreaker = false, false
	f.cfg.OverloadSeconds = 2
	f.record(id, "shared_overload", 3)
	require.True(t, f.read(id).RecentOverload)
	f.advance(2)
	require.Equal(t, AdaptiveState{RouteState: "healthy", AccountState: "healthy"}, f.read(id))
	f.cfg.RecentOverload, f.cfg.RouteHealth = false, true
	f.cfg.RouteCooldownSeconds = 4
	f.record(id, "shared_overload", 3)
	var ids []AdaptiveID
	for i := range 150 {
		ids = append(ids, AdaptiveID{AccountID: int64(i + 1), Platform: "p", Route: "r"})
	}
	states := f.Read(f.ctx, ids)
	require.Len(t, states, len(ids))
	for _, s := range states {
		require.Equal(t, "open", s.RouteState)
		require.Equal(t, 4, s.RetryAfterSeconds)
		require.False(t, s.RecentOverload)
	}
	require.NoError(t, f.client.Close())
	for _, h := range []*AdaptiveHealth{nil, NewAdaptiveHealth(nil), f.AdaptiveHealth} {
		require.Empty(t, h.Read(f.ctx, ids))
		require.Empty(t, h.Claim(f.ctx, id))
		require.False(t, h.Renew(f.ctx, id, "token"))
		require.Nil(t, h.Observe(f.ctx, id, "", "failure", f.cfg))
	}
}

// Opt in to a local Redis. The two clients share only the randomly named
// test namespace in DB 5. Cleanup enumerates the exact keys owned by the test.
func TestAdaptiveHealthRealRedis(t *testing.T) {
	addr := os.Getenv("SUB2API_TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("set SUB2API_TEST_REDIS_ADDR to a local Redis")
	}
	host, _, err := net.SplitHostPort(addr)
	require.NoError(t, err)
	require.True(t, host == "localhost" || net.ParseIP(host).IsLoopback(), "local test Redis only")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	prefix := "test:adaptive:" + rand.Text() + ":"
	newInstance := func() *AdaptiveHealth {
		client := redis.NewClient(&redis.Options{Addr: addr, DB: 5, MaxRetries: -1})
		t.Cleanup(func() { _ = client.Close() })
		require.NoError(t, client.Ping(ctx).Err())
		h := NewAdaptiveHealth(client)
		h.prefix = prefix
		return h
	}
	instances := []*AdaptiveHealth{newInstance(), newInstance()}
	ids := []AdaptiveID{
		{AccountID: 101, Platform: "p", Route: "shared", Key: "one"},
		{AccountID: 102, Platform: "p", Route: "shared", Key: "two"},
		{AccountID: 103, Platform: "p"},
	}
	root := instances[0].platformPrefix("p")
	keys := []string{root + "active", root + "abnormal", root + "warn"}
	for _, id := range ids {
		keys = append(keys, adaptiveDomainKeys(root, id)...)
	}
	t.Cleanup(func() {
		cleanup, stop := context.WithTimeout(context.Background(), 3*time.Second)
		defer stop()
		require.NoError(t, instances[0].client.Del(cleanup, keys...).Err())
	})

	cfg := DefaultAdaptiveSchedulingSettings()
	cfg.RouteCooldownSeconds = 1
	cfg.AccountCooldownSeconds = 1
	// Race across independent connection pools.
	const workers = 24
	race := func(run func(int) string) []string {
		start := make(chan struct{})
		replies := make([]string, workers)
		var wg sync.WaitGroup
		for i := range workers {
			wg.Go(func() {
				<-start
				replies[i] = run(i)
			})
		}
		close(start)
		wg.Wait()
		return replies
	}
	onlyWinner := func(replies []string) int {
		t.Helper()
		winners := []int{}
		for i, reply := range replies {
			if reply != "" {
				winners = append(winners, i)
			}
		}
		require.Len(t, winners, 1)
		return winners[0]
	}
	for _, scenario := range []struct {
		name string
		pool []AdaptiveID
		n    int
	}{
		{"route", ids[:2], 3},
		{"account", ids[2:], 20},
	} {
		t.Run(scenario.name, func(t *testing.T) {
			selectID := func(i int) AdaptiveID { return scenario.pool[i%len(scenario.pool)] }
			first := selectID(0)
			for i := range scenario.n - 1 {
				require.Nil(t, instances[i%2].Observe(ctx, selectID(i), "", "failure", cfg))
			}
			events := race(func(i int) string {
				if event := instances[i%2].Observe(ctx, selectID(i), "", "failure", cfg); event != nil {
					return event.Reason
				}
				return ""
			})
			require.Equal(t, scenario.name+"_open", events[onlyWinner(events)])
			state := instances[1].Read(ctx, scenario.pool)[first.AccountID]
			require.Equal(t, scenario.n, state.Samples)
			require.Equal(t, scenario.n, state.Failures)
			require.Eventually(t, func() bool {
				s := instances[0].Read(ctx, scenario.pool)[first.AccountID]
				return s.Reason == scenario.name+"_half_open"
			}, 5*time.Second, 25*time.Millisecond)
			tokens := race(func(i int) string { return instances[i%2].Claim(ctx, selectID(i)) })
			w := onlyWinner(tokens)
			id, token := selectID(w), tokens[w]
			peer := instances[1-w%2]
			require.True(t, peer.Read(ctx, scenario.pool)[first.AccountID].Probe)
			cfgOff := cfg
			cfgOff.RouteHealth = scenario.name != "route"
			cfgOff.AccountBreaker = scenario.name != "account"
			masked := first.withPolicy(cfgOff)
			hidden := peer.Read(ctx, []AdaptiveID{masked})[first.AccountID]
			require.False(t, hidden.Probe)
			require.Zero(t, hidden.RetryAfterSeconds)
			require.Empty(t, hidden.Reason)
			require.Empty(t, peer.Claim(ctx, masked))
			require.True(t, peer.Read(ctx, scenario.pool)[first.AccountID].Probe)
			require.True(t, peer.Renew(ctx, id, token))
			wrong := id
			wrong.Key += "-different"
			require.False(t, peer.Renew(ctx, wrong, token))
			require.Nil(t, peer.Observe(ctx, id, token, "cancel", cfg))
			next := peer.Claim(ctx, first)
			require.NotEmpty(t, next)
			require.NotEqual(t, token, next)
			require.False(t, instances[w%2].Renew(ctx, id, token))
			require.Nil(t, instances[w%2].Observe(ctx, id, token, "success", cfg))
			require.Empty(t, instances[w%2].Claim(ctx, first))
			event := instances[w%2].Observe(ctx, first, next, "success", cfg)
			require.NotNil(t, event)
			require.Equal(t, scenario.name+"_recovered", event.Reason)
			require.False(t, event.Probe)
			require.Nil(t, peer.Observe(ctx, first, next, "failure", cfg))
			require.Empty(t, peer.Claim(ctx, first))
		})
	}
	t.Run("atomic accounting", func(t *testing.T) {
		id := ids[2]
		race(func(i int) string {
			instances[i%2].Observe(ctx, id, "", "success", cfg)
			return ""
		})
		state := instances[1].Read(ctx, []AdaptiveID{id})[id.AccountID]
		require.Equal(t, workers, state.Samples)
		require.Zero(t, state.Failures)
	})
}
