//go:build unit

package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/stretchr/testify/require"
)

type monitorClaimObserver struct {
	*fakeLeaderLockCache
	attempted chan string
}

func (c monitorClaimObserver) TryAcquireLeaderLock(ctx context.Context, key, owner string, ttl time.Duration) (bool, error) {
	ok, err := c.fakeLeaderLockCache.TryAcquireLeaderLock(ctx, key, owner, ttl)
	select {
	case c.attempted <- owner:
	default:
	}
	return ok, err
}

func TestRunner_PeersShareOneCheckPerInterval(t *testing.T) {
	cache := &fakeLeaderLockCache{}
	m := &ChannelMonitor{ID: 7, Name: "m7", Enabled: true, IntervalSeconds: 60}
	svcA := &stubMonitorSvc{enabled: []*ChannelMonitor{m}}
	svcB := &stubMonitorSvc{enabled: []*ChannelMonitor{m}}
	a := newRunnerForTest(svcA)
	a.SetLeaderLock(cache)
	b := newRunnerForTest(svcB)
	peer := monitorClaimObserver{fakeLeaderLockCache: cache, attempted: make(chan string, 1)}
	b.SetLeaderLock(peer)
	defer a.Stop()
	defer b.Stop()

	a.Start()
	waitFor(t, monitorStartupProbeDelay+2*time.Second, "first instance checks after startup delay", func() bool { return svcA.runCount.Load() == 1 })
	b.Start()
	select {
	case owner := <-peer.attempted:
		require.Equal(t, b.instanceID, owner)
	case <-time.After(monitorStartupProbeDelay + 2*time.Second):
		t.Fatal("second instance did not try to claim the startup check")
	}
	b.Stop()
	require.Zero(t, svcB.runCount.Load(), "the check is claimed by the first instance")
	require.Equal(t, a.instanceID, cache.heldBy(channelMonitorCheckLockKeyPrefix+"7"))
}

func TestRunner_ScheduleChecksAtOnceEvenIfClaimed(t *testing.T) {
	cache := &fakeLeaderLockCache{}
	ok, err := cache.TryAcquireLeaderLock(context.Background(), channelMonitorCheckLockKeyPrefix+"9", "peer", time.Minute)
	require.NoError(t, err)
	require.True(t, ok)

	svc := &stubMonitorSvc{}
	r := newRunnerForTest(svc)
	r.SetLeaderLock(cache)
	defer r.Stop()
	r.Start()
	r.Schedule(&ChannelMonitor{ID: 9, Name: "m9", Enabled: true, IntervalSeconds: 60})
	waitFor(t, 2*time.Second, "edited monitor is checked at once", func() bool { return svc.runCount.Load() == 1 })
}

func TestRunner_ClaimErrorChecksAnyway(t *testing.T) {
	cache := &fakeLeaderLockCache{acquireErr: errors.New("redis down")}
	svc := &stubMonitorSvc{enabled: []*ChannelMonitor{{ID: 3, Name: "m3", Enabled: true, IntervalSeconds: 60}}}
	r := newRunnerForTest(svc)
	r.SetLeaderLock(cache)
	defer r.Stop()
	r.Start()
	waitFor(t, monitorStartupProbeDelay+2*time.Second, "check runs when the lock backend fails", func() bool { return svc.runCount.Load() == 1 })
}

func TestScheduledMonitor_ClaimTTLShorterThanShortestDelay(t *testing.T) {
	cases := []struct{ interval, jitter time.Duration }{
		{60 * time.Second, 0},
		{60 * time.Second, 20 * time.Second},
		{15 * time.Second, 0},
		{20 * time.Second, 10 * time.Second},
	}
	for _, tc := range cases {
		task := &scheduledMonitor{interval: tc.interval, jitter: tc.jitter}
		ttl := task.claimTTL()
		require.Positive(t, ttl)
		for i := 0; i < 500; i++ {
			require.Less(t, ttl, task.nextDelay(), "interval=%s jitter=%s", tc.interval, tc.jitter)
		}
	}
}
