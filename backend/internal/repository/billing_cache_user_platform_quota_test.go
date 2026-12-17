//go:build unit

package repository

import (
	"context"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
	"github.com/stretchr/testify/require"

	"github.com/Wei-Shaw/sub2api/internal/config"
	"github.com/Wei-Shaw/sub2api/internal/service"
)

func newMiniRedisCache(t *testing.T) (*billingCache, *miniredis.Miniredis) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	return &billingCache{rdb: rdb}, mr
}

func TestReleaseDirtyQuotaProbeDoesNotConsume(t *testing.T) {
	cache, redisServer := newMiniRedisCache(t)
	ctx := context.Background()
	if err := cache.rdb.SAdd(ctx, userPlatformQuotaDirtySetKey(), "7:openai").Err(); err != nil {
		t.Fatal(err)
	}
	for attempt := 0; attempt < 2; attempt++ {
		if count, err := cache.PendingPlatformQuotaWrites(ctx); err != nil || count != 1 {
			t.Fatalf("unexpected dirty count %d, %v", count, err)
		}
	}
	redisServer.Del(userPlatformQuotaDirtySetKey())
	if err := redisServer.Set(userPlatformQuotaDirtySetKey(), "wrong type"); err != nil {
		t.Fatal(err)
	}
	if _, err := cache.PendingPlatformQuotaWrites(ctx); err == nil {
		t.Fatal("invalid dirty set treated as empty")
	}
}

func TestUserPlatformQuotaCache_GetMissReturnsNotFound(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	entry, ok, err := c.GetUserPlatformQuotaCache(context.Background(), 1, "anthropic")
	if err != nil {
		t.Fatal(err)
	}
	if ok || entry != nil {
		t.Errorf("expected miss, got ok=%v entry=%v", ok, entry)
	}
}

func TestUserPlatformQuotaCache_SetThenGet(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	ctx := context.Background()
	dailyLimit := 20.0
	ts := time.Date(2024, 5, 1, 0, 0, 0, 0, time.UTC)
	in := &service.UserPlatformQuotaCacheEntry{
		DailyUsageUSD:    1.5,
		WeeklyUsageUSD:   3.0,
		MonthlyUsageUSD:  10.0,
		Version:          7,
		SchemaVersion:    service.UserPlatformQuotaCacheSchemaV1,
		DailyLimitUSD:    &dailyLimit,
		DailyWindowStart: &ts,
	}
	if err := c.SetUserPlatformQuotaCache(ctx, 1, "openai", in, time.Minute); err != nil {
		t.Fatal(err)
	}
	got, ok, err := c.GetUserPlatformQuotaCache(ctx, 1, "openai")
	if err != nil || !ok {
		t.Fatalf("get: ok=%v err=%v", ok, err)
	}
	if got.DailyUsageUSD != 1.5 || got.WeeklyUsageUSD != 3.0 || got.MonthlyUsageUSD != 10.0 || got.Version != 7 {
		t.Errorf("got = %+v, want %+v", got, in)
	}
	if got.SchemaVersion != service.UserPlatformQuotaCacheSchemaV1 {
		t.Errorf("SchemaVersion = %d, want %d", got.SchemaVersion, service.UserPlatformQuotaCacheSchemaV1)
	}
	if got.DailyLimitUSD == nil || *got.DailyLimitUSD != dailyLimit {
		t.Errorf("DailyLimitUSD = %v, want %v", got.DailyLimitUSD, dailyLimit)
	}
	if got.DailyWindowStart == nil || !got.DailyWindowStart.Equal(ts) {
		t.Errorf("DailyWindowStart = %v, want %v", got.DailyWindowStart, ts)
	}
}

func TestUserPlatformQuotaCache_NilLimitSetThenGet(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	ctx := context.Background()
	in := &service.UserPlatformQuotaCacheEntry{
		DailyUsageUSD: 1.0,
		SchemaVersion: service.UserPlatformQuotaCacheSchemaV1,
		// DailyLimitUSD nil → 无限额
	}
	if err := c.SetUserPlatformQuotaCache(ctx, 1, "openai", in, time.Minute); err != nil {
		t.Fatal(err)
	}
	got, ok, err := c.GetUserPlatformQuotaCache(ctx, 1, "openai")
	if err != nil || !ok {
		t.Fatalf("get: ok=%v err=%v", ok, err)
	}
	if got.DailyLimitUSD != nil {
		t.Errorf("DailyLimitUSD should be nil for unlimited, got %v", got.DailyLimitUSD)
	}
}

func TestUserPlatformQuotaCache_IncrMissIsNoop(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	if err := c.IncrUserPlatformQuotaUsageCache(context.Background(), 1, "openai", 0.5, time.Minute, false); err != nil {
		t.Fatal(err)
	}
	_, ok, _ := c.GetUserPlatformQuotaCache(context.Background(), 1, "openai")
	if ok {
		t.Error("expected key absent after no-op incr")
	}
}

func TestReleaseSettlementQuotaRequiresConfirmedWrite(t *testing.T) {
	cache, _ := newMiniRedisCache(t)
	ctx := context.Background()
	written, err := cache.IncrUserPlatformQuotaUsageChecked(ctx, 2, "openai", 0.5, time.Minute, true)
	if err != nil || written {
		t.Fatalf("unexpected missing entry result %v %v", written, err)
	}
	pending, err := cache.PendingPlatformQuotaWrites(ctx)
	require.NoError(t, err)
	require.EqualValues(t, 1, pending)
	require.Error(t, cache.SetUserPlatformQuotaCache(ctx, 2, "openai", &service.UserPlatformQuotaCacheEntry{SchemaVersion: service.UserPlatformQuotaCacheSchemaV1}, time.Minute))
	if err := cache.SetUserPlatformQuotaCache(ctx, 1, "openai", &service.UserPlatformQuotaCacheEntry{Version: 1, SchemaVersion: service.UserPlatformQuotaCacheSchemaV1}, time.Minute); err != nil {
		t.Fatal(err)
	}
	written, err = cache.IncrUserPlatformQuotaUsageChecked(ctx, 1, "openai", 0.5, time.Minute, true)
	if err != nil || !written {
		t.Fatalf("missing quota write %v %v", written, err)
	}
}

func TestReleaseDirtyQuotaProtectsRefillAndReclaim(t *testing.T) {
	ctx := context.Background()
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	now := time.Now()
	old := &service.UserPlatformQuotaCacheEntry{SchemaVersion: service.UserPlatformQuotaCacheSchemaV1, MonthlyUsageUSD: 5, DailyWindowStart: &now, WeeklyWindowStart: &now, MonthlyWindowStart: &now}
	require.NoError(t, cache.SetUserPlatformQuotaCache(ctx, 9, "openai", old, time.Hour))
	require.NoError(t, cache.IncrUserPlatformQuotaUsageCache(ctx, 9, "openai", 1, time.Hour, true))
	server.FastForward(25 * time.Hour)
	require.Error(t, cache.SetUserPlatformQuotaCache(ctx, 9, "openai", old, time.Hour))
	keys, err := cache.ClaimPlatformQuotaWrites(ctx, "first", 1)
	require.NoError(t, err)
	require.Len(t, keys, 1)
	require.Error(t, cache.SetUserPlatformQuotaCache(ctx, 9, "openai", old, time.Hour))
	snapshots, err := cache.BatchGetUserPlatformQuotaCache(ctx, keys)
	require.NoError(t, err)
	require.NotNil(t, snapshots[0])
	require.EqualValues(t, 6, snapshots[0].MonthlyUsageUSD)
	require.NoError(t, cache.IncrUserPlatformQuotaUsageCache(ctx, 9, "openai", 1, time.Hour, true))
	require.NoError(t, cache.FinishPlatformQuotaWrites(ctx, "first", keys, false))
	server.FastForward(25 * time.Hour)
	keys, err = cache.ClaimPlatformQuotaWrites(ctx, "second", 1)
	require.NoError(t, err)
	snapshots, err = cache.BatchGetUserPlatformQuotaCache(ctx, keys)
	require.NoError(t, err)
	require.NotNil(t, snapshots[0])
	require.EqualValues(t, 7, snapshots[0].MonthlyUsageUSD)
	require.NoError(t, cache.FinishPlatformQuotaWrites(ctx, "second", keys, false))
	require.Error(t, cache.SetUserPlatformQuotaCache(ctx, 9, "openai", old, time.Hour))
	server.FastForward(2 * time.Hour)
	require.False(t, server.Exists(userPlatformQuotaCacheKey(9, "openai")))
}

type staleQuotaSource struct {
	service.UserPlatformQuotaRepository
	value *service.UserPlatformQuotaRecord
}

func (source *staleQuotaSource) GetByUserPlatform(context.Context, int64, string) (*service.UserPlatformQuotaRecord, error) {
	return source.value, nil
}

func TestReleaseDirtyQuotaEvictionRejectsAdmission(t *testing.T) {
	ctx := context.Background()
	cache, server := newMiniRedisCache(t)
	defer cache.rdb.Close()
	cfg := &config.Config{}
	cfg.Database.UserPlatformQuotaFlusherEnabled = true
	cfg.Billing.UserPlatformQuotaCacheTTLSeconds = 86400
	now, limit := time.Now(), 10.0
	source := &staleQuotaSource{value: &service.UserPlatformQuotaRecord{MonthlyLimitUSD: &limit, MonthlyUsageUSD: 5, DailyWindowStart: &now, WeeklyWindowStart: &now, MonthlyWindowStart: &now}}
	billing := service.NewBillingCacheService(cache, nil, nil, nil, nil, nil, cfg, source)
	defer billing.Stop()
	check := func() error {
		return billing.CheckUserPlatformQuotaEligibilityForRequest(ctx, &service.User{ID: 9}, nil, nil, "openai")
	}
	require.NoError(t, check())
	billing.IncrementUserPlatformQuotaUsage(9, "openai", 1)
	require.Error(t, cache.DeleteUserPlatformQuotaCache(ctx, 9, "openai"))
	require.Error(t, check())
	server.Del(userPlatformQuotaCacheKey(9, "openai"))
	require.Error(t, check())
	keys, err := cache.ClaimPlatformQuotaWrites(ctx, "old", 1)
	require.NoError(t, err)
	source.value = nil
	require.Error(t, check())
	snapshots, err := cache.BatchGetUserPlatformQuotaCache(ctx, keys)
	require.NoError(t, err)
	require.Len(t, snapshots, 1)
	require.Nil(t, snapshots[0])
	pending, err := cache.PendingPlatformQuotaWrites(ctx)
	require.NoError(t, err)
	require.EqualValues(t, 1, pending)
}

func TestUserPlatformQuotaCache_IncrHitAccumulates(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	ctx := context.Background()
	// SchemaVersion 必须显式设为 V1,否则 Lua 脚本会因 schema 不匹配而 return 0,跳过累加。
	_ = c.SetUserPlatformQuotaCache(ctx, 1, "openai", &service.UserPlatformQuotaCacheEntry{
		Version:       1,
		SchemaVersion: service.UserPlatformQuotaCacheSchemaV1,
	}, time.Minute)
	if err := c.IncrUserPlatformQuotaUsageCache(ctx, 1, "openai", 0.5, time.Minute, false); err != nil {
		t.Fatal(err)
	}
	if err := c.IncrUserPlatformQuotaUsageCache(ctx, 1, "openai", 0.25, time.Minute, false); err != nil {
		t.Fatal(err)
	}
	got, _, _ := c.GetUserPlatformQuotaCache(ctx, 1, "openai")
	if got.DailyUsageUSD != 0.75 || got.WeeklyUsageUSD != 0.75 || got.MonthlyUsageUSD != 0.75 {
		t.Errorf("got %+v, want daily/weekly/monthly=0.75", got)
	}
	if got.Version != 3 {
		t.Errorf("version = %d, want 3 (initial 1 + 2 incr)", got.Version)
	}
}

func TestUserPlatformQuotaCache_Delete(t *testing.T) {
	c, _ := newMiniRedisCache(t)
	ctx := context.Background()
	_ = c.SetUserPlatformQuotaCache(ctx, 1, "openai", &service.UserPlatformQuotaCacheEntry{Version: 1}, time.Minute)
	if err := c.DeleteUserPlatformQuotaCache(ctx, 1, "openai"); err != nil {
		t.Fatal(err)
	}
	_, ok, _ := c.GetUserPlatformQuotaCache(ctx, 1, "openai")
	if ok {
		t.Error("expected miss after delete")
	}
}
