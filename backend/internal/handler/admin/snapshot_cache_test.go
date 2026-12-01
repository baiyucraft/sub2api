//go:build unit

package admin

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/adminaccess"
	"github.com/stretchr/testify/require"
)

func TestReportSnapshotWaiterCancellation(t *testing.T) {
	cache := newSnapshotCache(reportSnapshotRetention)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	started := make(chan struct{})
	release := make(chan struct{})
	first := make(chan error, 1)
	var loads atomic.Int32
	load := func(ctx context.Context) (any, error) {
		loads.Add(1)
		close(started)
		select {
		case <-release:
			return "result", nil
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	go func() {
		_, _, err := cache.LoadReport(ctx, "shared", "prefer", load)
		first <- err
	}()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("shared query did not start")
	}
	cancel()
	require.ErrorIs(t, <-first, context.Canceled)
	go func() {
		// Let the waiting request release the query while it is still in flight.
		<-time.After(20 * time.Millisecond)
		close(release)
	}()
	entry, _, err := cache.LoadReport(context.Background(), "shared", "refresh", load)
	require.NoError(t, err)
	require.Equal(t, "result", entry.Payload)
	require.Equal(t, int32(1), loads.Load())
}

func TestReportSnapshotStaleFailureAndRefresh(t *testing.T) {
	cache := newSnapshotCache(reportSnapshotRetention)
	ctx := context.Background()
	initial, _, err := cache.LoadReport(ctx, "report", "prefer", func(context.Context) (any, error) { return "old", nil })
	require.NoError(t, err)
	key := mustMarshalDashboardCacheKey([]string{"report"})
	initial.GeneratedAt = initial.GeneratedAt.Add(-2 * time.Minute)
	cache.items[key] = initial
	failure := errors.New("query failed")
	started := make(chan struct{})
	release := make(chan struct{})
	load := func(context.Context) (any, error) {
		close(started)
		<-release
		return nil, failure
	}
	stale, hit, err := cache.LoadReport(ctx, "report", "prefer", load)
	require.NoError(t, err)
	require.True(t, hit)
	require.Equal(t, initial, stale)
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("background query did not start")
	}
	cache.mu.RLock()
	pending := cache.reports[key]
	cache.mu.RUnlock()
	close(release)
	<-pending.done
	require.ErrorIs(t, pending.err, failure)
	stored, ok := cache.Get(key)
	require.True(t, ok)
	require.Equal(t, initial, stored)

	// Fill the background limit. A manual refresh still waits for a new query.
	for range cap(reportSnapshotBackground) {
		reportSnapshotBackground <- struct{}{}
		defer func() { <-reportSnapshotBackground }()
	}
	stale, hit, err = cache.LoadReport(ctx, "report", "prefer", func(context.Context) (any, error) { return "unexpected", nil })
	require.NoError(t, err)
	require.True(t, hit)
	require.Equal(t, initial, stale)
	refreshed, hit, err := cache.LoadReport(ctx, "report", "refresh", func(context.Context) (any, error) { return "new", nil })
	require.NoError(t, err)
	require.False(t, hit)
	require.Equal(t, "new", refreshed.Payload)
	require.True(t, refreshed.GeneratedAt.After(initial.GeneratedAt))
}

func TestReportSnapshotInvalidationAndPermissionIsolation(t *testing.T) {
	cache := newSnapshotCache(reportSnapshotRetention)
	ctx := context.Background()
	started := make(chan struct{})
	release := make(chan struct{})
	old := make(chan error, 1)
	go func() {
		_, _, err := cache.LoadReport(ctx, "report", "prefer", func(context.Context) (any, error) {
			close(started)
			<-release
			return "previous cost", nil
		})
		old <- err
	}()
	select {
	case <-started:
	case <-time.After(2 * time.Second):
		t.Fatal("initial query did not start")
	}
	cache.Clear()
	updated, _, err := cache.LoadReport(ctx, "report", "prefer", func(context.Context) (any, error) { return "new cost", nil })
	close(release)
	require.NoError(t, err)
	require.ErrorIs(t, <-old, errReportSnapshotInvalidated)

	restricted := adminaccess.WithPrincipal(ctx, &adminaccess.Principal{KeyID: "test-key"})
	entry, hit, err := cache.LoadReport(restricted, "report", "prefer", func(context.Context) (any, error) { return "restricted", nil })
	require.NoError(t, err)
	require.False(t, hit)
	require.Equal(t, "restricted", entry.Payload)
	entry, hit, err = cache.LoadReport(ctx, "report", "prefer", func(context.Context) (any, error) { return "unexpected", nil })
	require.NoError(t, err)
	require.True(t, hit)
	require.Equal(t, updated, entry)
}

func TestSnapshotCache_SetAndGet(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)

	entry := c.Set("key1", map[string]string{"hello": "world"})
	require.NotEmpty(t, entry.ETag)
	require.NotNil(t, entry.Payload)

	got, ok := c.Get("key1")
	require.True(t, ok)
	require.Equal(t, entry.ETag, got.ETag)
}

func TestSnapshotCache_Expiration(t *testing.T) {
	c := newSnapshotCache(1 * time.Millisecond)

	c.Set("key1", "value")
	time.Sleep(5 * time.Millisecond)

	_, ok := c.Get("key1")
	require.False(t, ok, "expired entry should not be returned")
}

func TestSnapshotCache_GetEmptyKey(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	_, ok := c.Get("")
	require.False(t, ok)
}

func TestSnapshotCache_GetMiss(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	_, ok := c.Get("nonexistent")
	require.False(t, ok)
}

func TestSnapshotCache_NilReceiver(t *testing.T) {
	var c *snapshotCache
	_, ok := c.Get("key")
	require.False(t, ok)

	entry := c.Set("key", "value")
	require.Empty(t, entry.ETag)
}

func TestSnapshotCache_SetEmptyKey(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)

	// Set with empty key should return entry but not store it
	entry := c.Set("", "value")
	require.NotEmpty(t, entry.ETag)

	_, ok := c.Get("")
	require.False(t, ok)
}

func TestSnapshotCache_DefaultTTL(t *testing.T) {
	c := newSnapshotCache(0)
	require.Equal(t, 30*time.Second, c.ttl)

	c2 := newSnapshotCache(-1 * time.Second)
	require.Equal(t, 30*time.Second, c2.ttl)
}

func TestSnapshotCache_ETagDeterministic(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	payload := map[string]int{"a": 1, "b": 2}

	entry1 := c.Set("k1", payload)
	entry2 := c.Set("k2", payload)
	require.Equal(t, entry1.ETag, entry2.ETag, "same payload should produce same ETag")
}

func TestSnapshotCache_ETagFormat(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	entry := c.Set("k", "test")
	// ETag should be quoted hex string: "abcdef..."
	require.True(t, len(entry.ETag) > 2)
	require.Equal(t, byte('"'), entry.ETag[0])
	require.Equal(t, byte('"'), entry.ETag[len(entry.ETag)-1])
}

func TestBuildETagFromAny_UnmarshalablePayload(t *testing.T) {
	// channels are not JSON-serializable
	etag := buildETagFromAny(make(chan int))
	require.Empty(t, etag)
}

func TestSnapshotCache_GetOrLoad_MissThenHit(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	var loads atomic.Int32

	entry, hit, err := c.GetOrLoad("key1", func() (any, error) {
		loads.Add(1)
		return map[string]string{"hello": "world"}, nil
	})
	require.NoError(t, err)
	require.False(t, hit)
	require.NotEmpty(t, entry.ETag)
	require.Equal(t, int32(1), loads.Load())

	entry2, hit, err := c.GetOrLoad("key1", func() (any, error) {
		loads.Add(1)
		return map[string]string{"unexpected": "value"}, nil
	})
	require.NoError(t, err)
	require.True(t, hit)
	require.Equal(t, entry.ETag, entry2.ETag)
	require.Equal(t, int32(1), loads.Load())
}

func TestSnapshotCache_GetOrLoad_ConcurrentSingleflight(t *testing.T) {
	c := newSnapshotCache(5 * time.Second)
	var loads atomic.Int32
	start := make(chan struct{})
	const callers = 8
	errCh := make(chan error, callers)

	var wg sync.WaitGroup
	wg.Add(callers)
	for range callers {
		go func() {
			defer wg.Done()
			<-start
			_, _, err := c.GetOrLoad("shared", func() (any, error) {
				loads.Add(1)
				time.Sleep(20 * time.Millisecond)
				return "value", nil
			})
			errCh <- err
		}()
	}
	close(start)
	wg.Wait()
	close(errCh)

	for err := range errCh {
		require.NoError(t, err)
	}

	require.Equal(t, int32(1), loads.Load())
}

func TestParseBoolQueryWithDefault(t *testing.T) {
	tests := []struct {
		name string
		raw  string
		def  bool
		want bool
	}{
		{"empty returns default true", "", true, true},
		{"empty returns default false", "", false, false},
		{"1", "1", false, true},
		{"true", "true", false, true},
		{"TRUE", "TRUE", false, true},
		{"yes", "yes", false, true},
		{"on", "on", false, true},
		{"0", "0", true, false},
		{"false", "false", true, false},
		{"FALSE", "FALSE", true, false},
		{"no", "no", true, false},
		{"off", "off", true, false},
		{"whitespace trimmed", "  true  ", false, true},
		{"unknown returns default true", "maybe", true, true},
		{"unknown returns default false", "maybe", false, false},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got := parseBoolQueryWithDefault(tc.raw, tc.def)
			require.Equal(t, tc.want, got)
		})
	}
}
