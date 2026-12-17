//go:build unit

package repository

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/pkg/releasefile"
	"github.com/Wei-Shaw/sub2api/internal/service"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"
)

func TestReleaseDirtyQuotaClaimTimeoutAndRetry(t *testing.T) {
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "blue")
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	ctx := context.Background()
	dirty := userPlatformQuotaDirtySetKey()
	require.NoError(t, cache.rdb.SAdd(ctx, dirty, "7:openai").Err())
	require.NoError(t, cache.rdb.Expire(ctx, dirty, time.Hour).Err())
	keys, err := cache.ClaimPlatformQuotaWrites(ctx, "old", 10)
	require.NoError(t, err)
	require.Len(t, keys, 1)
	timedOut, cancel := context.WithDeadline(ctx, time.Now().Add(-time.Second))
	defer cancel()
	_, err = cache.BatchGetUserPlatformQuotaCache(timedOut, keys)
	require.ErrorIs(t, err, context.DeadlineExceeded)
	require.ErrorIs(t, cache.FinishPlatformQuotaWrites(timedOut, "old", keys, true), context.DeadlineExceeded)
	server.FastForward(2 * 24 * time.Hour)
	other := &billingCache{rdb: redis.NewClient(&redis.Options{Addr: server.Addr()})}
	defer other.rdb.Close()
	pending, err := other.PendingPlatformQuotaWrites(ctx)
	require.NoError(t, err)
	require.EqualValues(t, 1, pending)
	_, err = other.ClaimPlatformQuotaWrites(ctx, "new", 1)
	require.Error(t, err)
	_, err = BillingHandoff(ctx, t.TempDir(), other.rdb, toManaged, strings.Repeat("a", 64))
	require.ErrorContains(t, err, "quota claims")
	require.NoError(t, cache.FinishPlatformQuotaWrites(ctx, "old", keys, true))
	server.FastForward(2 * 24 * time.Hour)
	keys, err = other.ClaimPlatformQuotaWrites(ctx, "new", 1)
	require.NoError(t, err)
	require.Len(t, keys, 1)
	require.Error(t, cache.FinishPlatformQuotaWrites(ctx, "old", keys, false))
	require.NoError(t, cache.rdb.SAdd(ctx, dirty, "7:openai").Err())
	require.NoError(t, other.FinishPlatformQuotaWrites(ctx, "new", keys, false))
	pending, err = cache.PendingPlatformQuotaWrites(ctx)
	require.NoError(t, err)
	require.EqualValues(t, 1, pending)
}

func TestBillingHandoffRequiresProofAndCleanHistory(t *testing.T) {
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "green")
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	ctx := context.Background()
	directory := t.TempDir()
	digest := strings.Repeat("b", 64)
	_, err := AcquireBillingWriter(ctx, directory, cache.rdb, true)
	require.Error(t, err)
	for _, invalid := range []string{"", "unknown", strings.ToUpper(digest)} {
		_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, invalid)
		require.Error(t, err)
	}
	require.NoError(t, cache.rdb.SAdd(ctx, userPlatformQuotaDirtySetKey(), "7:openai").Err())
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	require.Error(t, err)
	server.Del(userPlatformQuotaDirtySetKey())
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	require.ErrorContains(t, err, "unreconciled settlement history")
	directory = t.TempDir()
	root := filepath.Join(directory, ".sub2api-settlements")
	require.NoError(t, os.MkdirAll(filepath.Join(root, "blue"), 0700))
	require.NoError(t, os.WriteFile(filepath.Join(root, "blue.lock"), nil, 0600))
	path := filepath.Join(root, "blue", "receipt.json")
	require.NoError(t, os.WriteFile(path, []byte(`{"schema":1,"instance_id":"blue","boot_id":"old","accepted":1,"completed":0,"pending_durable":1,"jobs":{"a2c00352-fa32-43c4-9512-684b4f90674d":"legacy_quota"}}`), 0600))
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	require.ErrorContains(t, err, "empty settlement receipt")
	require.False(t, server.Exists(billingModeKey))
}

func TestBillingHandoffOrdinaryHistory(t *testing.T) {
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "blue")
	t.Setenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED", "0")
	for _, mode := range []string{"unlogged", "dirty", "claimed", "unclean"} {
		t.Run(mode, func(t *testing.T) {
			cache, server := newMiniRedisCache(t)
			defer cache.rdb.Close()
			directory := t.TempDir()
			ctx := context.Background()
			proof := strings.Repeat("b", 64)
			require.NoError(t, cache.SetUserBalance(ctx, 9, 10))
			marker := filepath.Join(directory, ".sub2api-ordinary-quota-active")
			switch mode {
			case "dirty":
				require.NoError(t, cache.rdb.SAdd(ctx, userPlatformQuotaDirtySetKey(), "9:openai").Err())
			case "claimed":
				require.NoError(t, cache.rdb.HSet(ctx, quotaFlushingKey, "9:openai", "old").Err())
			case "unclean":
				require.NoError(t, os.WriteFile(marker, []byte("previous"), 0600))
			}
			if mode != "unlogged" {
				_, err := AcquireBillingWriter(ctx, directory, cache.rdb, false)
				require.Error(t, err)
				server.Del(userPlatformQuotaDirtySetKey())
				server.Del(quotaFlushingKey)
				_, err = AcquireBillingWriter(ctx, directory, cache.rdb, false)
				require.Error(t, err)
				_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, proof)
				require.Error(t, err)
				if mode != "unclean" {
					marker = filepath.Join(directory, ".sub2api-settlements", ".legacy-quota")
				}
				require.NoError(t, os.Rename(marker, filepath.Join(directory, "reviewed-evidence")))
			}
			_, err := BillingHandoff(ctx, directory, cache.rdb, toManaged, "")
			require.Error(t, err)
			require.True(t, server.Exists(billingBalanceKey(9)))
			_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, proof)
			require.NoError(t, err)
			require.False(t, server.Exists(billingBalanceKey(9)))
		})
	}
}

func TestBillingHandoffWriterIsolationAndReverse(t *testing.T) {
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "green")
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	ctx := context.Background()
	directory := t.TempDir()
	digest := strings.Repeat("a", 64)
	ordinary, err := AcquireBillingWriter(ctx, directory, cache.rdb, false)
	require.NoError(t, err)
	_, err = AcquireBillingWriter(ctx, directory, cache.rdb, false)
	require.Error(t, err)
	written := make(chan struct{})
	resume := make(chan struct{})
	go func() {
		defer close(written)
		<-resume
		_ = cache.SetUserBalance(ctx, 7, 10)
		_ = cache.SetUserPlatformQuotaCache(ctx, 7, "openai", &service.UserPlatformQuotaCacheEntry{DailyUsageUSD: 5}, time.Hour)
	}()
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	close(resume)
	<-written
	require.ErrorContains(t, err, "writers still active")
	require.True(t, server.Exists(billingBalanceKey(7)))
	require.True(t, server.Exists(userPlatformQuotaCacheKey(7, "openai")))
	require.NoError(t, ordinary.Close())
	for attempt := 0; attempt < 2; attempt++ {
		receipt, err := BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
		require.NoError(t, err)
		require.Equal(t, &BillingHandoffReceipt{Schema: 1, Direction: toManaged, Digest: digest, CacheCleared: true}, receipt)
	}
	require.False(t, server.Exists(billingBalanceKey(7)))
	require.False(t, server.Exists(userPlatformQuotaCacheKey(7, "openai")))
	_, err = AcquireBillingWriter(ctx, directory, cache.rdb, false)
	require.Error(t, err)
	blue, err := AcquireBillingWriter(ctx, directory, cache.rdb, true)
	require.NoError(t, err)
	green, err := AcquireBillingWriter(ctx, directory, cache.rdb, true)
	require.NoError(t, err)
	require.NoError(t, blue.Close())
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "writers still active")
	require.NoError(t, green.Close())
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "missing settlement history")
	root := filepath.Join(directory, ".sub2api-settlements")
	require.NoError(t, os.MkdirAll(filepath.Join(root, "green"), 0700))
	require.NoError(t, os.WriteFile(filepath.Join(root, "green.lock"), nil, 0600))
	require.NoError(t, os.WriteFile(filepath.Join(root, "green", "receipt.json"), []byte(`{"schema":1,"instance_id":"green","boot_id":"last","accepted":1,"completed":1,"pending_durable":0,"jobs":{}}`), 0600))
	require.NoError(t, cache.SetUserBalance(ctx, 7, 10))
	require.NoError(t, server.Set("billing:hold:7", "keep"))
	for attempt := 0; attempt < 2; attempt++ {
		_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
		require.NoError(t, err)
	}
	require.False(t, server.Exists(billingBalanceKey(7)))
	require.True(t, server.Exists("billing:hold:7"))
	ordinary, err = AcquireBillingWriter(ctx, directory, cache.rdb, false)
	require.NoError(t, err)
	require.NoError(t, ordinary.Close())
	server.Del(billingModeKey)
	_, err = AcquireBillingWriter(ctx, directory, cache.rdb, false)
	require.Error(t, err)
}

func TestBillingHandoffProcessLock(t *testing.T) {
	if path := os.Getenv("SUB2API_TEST_WRITER_LOCK"); path != "" {
		lock, err := releasefile.TryLock(path)
		require.NoError(t, err)
		require.Nil(t, lock)
		return
	}
	path := filepath.Join(t.TempDir(), billingModeFile+".lock")
	lock, err := releasefile.TrySharedLock(path)
	require.NoError(t, err)
	require.NotNil(t, lock)
	defer lock.Close()
	child := exec.Command(os.Args[0], "-test.run=^TestBillingHandoffProcessLock$")
	child.Env = append(os.Environ(), "SUB2API_TEST_WRITER_LOCK="+path)
	output, err := child.CombinedOutput()
	require.NoError(t, err, string(output))
}

func TestBillingHandoffCandidateHistory(t *testing.T) {
	ctx := context.Background()
	directory := t.TempDir()
	root := filepath.Join(directory, ".sub2api-settlements")
	digest := strings.Repeat("c", 64)
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	makeReceipt := func(instance string) {
		t.Helper()
		require.NoError(t, os.MkdirAll(filepath.Join(root, instance), 0700))
		require.NoError(t, os.WriteFile(filepath.Join(root, instance+".lock"), nil, 0600))
		data := `{"schema":1,"instance_id":"` + instance + `","boot_id":"last","accepted":1,"completed":1,"pending_durable":0,"jobs":{}}`
		require.NoError(t, os.WriteFile(filepath.Join(root, instance, "receipt.json"), []byte(data), 0600))
	}
	makeReceipt("prior")
	for _, instance := range []string{"", ".", "..", "../prior", "prior", ".legacy-quota", strings.Repeat("a", 129)} {
		t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", instance)
		_, err := BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
		require.Error(t, err, instance)
		require.False(t, server.Exists(billingModeKey))
	}
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "new-active")
	_, err := BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	require.NoError(t, err)
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "contradicts candidate")
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "prior")
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "conflicting billing candidate")
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "other-active")
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
	require.ErrorContains(t, err, "conflicting billing candidate")
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "new-active")
	t.Setenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED", "1")
	require.NoError(t, os.WriteFile(filepath.Join(root, "new-active.lock"), nil, 0600))
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "unreconciled settlement history")
	makeReceipt("new-active")
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.ErrorContains(t, err, "contradicts candidate")
	t.Setenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED", "0")
	require.NoError(t, server.Set(billingModeKey, toOrdinary+":"+digest))
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
	require.NoError(t, err)
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "next-active")
	_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, strings.Repeat("f", 64))
	require.NoError(t, err)
	require.NoError(t, os.Remove(filepath.Join(directory, billingCandidateFile)))
	t.Setenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED", "1")
	_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, strings.Repeat("f", 64))
	require.ErrorContains(t, err, "missing or invalid billing candidate")
}

func TestBillingHandoffNeverStarted(t *testing.T) {
	t.Setenv("SUB2API_BILLING_CANDIDATE_INSTANCE", "blue")
	ctx := context.Background()
	digest := strings.Repeat("d", 64)
	for _, phase := range []string{"before", "redis", "committed"} {
		t.Run(phase, func(t *testing.T) {
			directory := t.TempDir()
			cache, server := newMiniRedisCache(t)
			defer cache.rdb.Close()
			if phase == "redis" {
				require.NoError(t, server.Set(billingModeKey, toManaged+":"+digest))
			}
			if phase == "committed" {
				_, err := BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
				require.NoError(t, err)
			}
			_, err := BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
			require.Error(t, err)
			t.Setenv("SUB2API_BILLING_CANDIDATE_NEVER_STARTED", "1")
			_, err = BillingHandoff(ctx, directory, cache.rdb, toManaged, digest)
			require.Error(t, err)
			for attempt := 0; attempt < 2; attempt++ {
				_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
				require.NoError(t, err)
			}
			lock, err := AcquireBillingWriter(ctx, directory, cache.rdb, false)
			require.NoError(t, err)
			require.NoError(t, lock.Close())
			require.NoError(t, os.MkdirAll(filepath.Join(directory, ".sub2api-settlements", "missing"), 0700))
			_, err = BillingHandoff(ctx, directory, cache.rdb, toOrdinary, digest)
			require.Error(t, err)
		})
	}
}
